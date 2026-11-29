"""gh-2244: every call of the in-process runner starts as a new jm process.

`run_cli` runs many jm commands in one Python process (gh-1374). Three
advisories deduplicated in module-level sets that lived for that process
(`_keys._SEEN`, `_extrahook._SEEN`, `_config._RETIRED_PLATFORMS_SAID`), so
once one printed in a pytest worker every later call skipped it, and a test
asserting the warning ABSENT passed whatever jm did: gh-2115's ``out_cols``
check stayed green with ``out_cols`` removed from `_keys.METHOD_KEYS`.

Now every such memo is declared through `_perprocess.per_process`, and
`run_cli` calls `_perprocess.fresh`, which empties each one. The warnings
dedup through one set, `_report.warn(..., once=True)`.

What this file holds, without a list of the memos to hold it to:

- every module-level value that a function in the package mutates or
  rebinds, and every ``functools`` cache, is FOUND by reading the source;
  each must be declared per-process, or be named in `_NOT_PER_PROCESS` with
  why a new process would see the same thing -- so a new memo fails here
  until someone answers that question for it;
- every declared one is emptied by `run_cli`, by behaviour: filled, then
  read back after a call;
- a warning one call prints, the next call prints again, and one call
  still prints it once.
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _jmrun import run_cli  # noqa: E402

_PKG = Path(__file__).resolve().parent.parent / "src" / "just_makeit"

#: Method names that change a container in place.
_MUTATORS = frozenset(
    {
        "add",
        "append",
        "appendleft",
        "clear",
        "discard",
        "extend",
        "insert",
        "pop",
        "popitem",
        "remove",
        "setdefault",
        "update",
    }
)

#: Decorators that keep a function's results for the life of the process.
_CACHES = frozenset({"cache", "lru_cache"})

#: Scoped to one command: bound on entry to a context manager (or a
#: function's ``try``) and put back on every way out, so a command that
#: ends -- raising or not -- leaves the initial value behind. Checked by
#: behaviour below, after a call.
SCOPED = "scoped"

#: Module-level state that is not per process, and why a new process would
#: see the same thing. A finding absent from here and not declared through
#: `per_process` fails `test_every_process_memo_is_declared_or_explained`;
#: an entry here that the scan no longer finds fails as stale.
_NOT_PER_PROCESS = {
    ("_csym", "_JM_MACROS"): (
        "parsed from jm's own jm_perf.h template: the same in every process"
    ),
    ("_pythons", "_jm_metadata"): (
        "jm's installed metadata: the same in every process, and a fresh "
        "read cost ~0.6 s on 3.9 (#2633)"
    ),
    ("_docsync", "_enum_blocks"): (
        "read off jm's own emitters: the same in every process"
    ),
    ("_createonly", "_compile"): (
        "a pure function of its arguments: a cold cache answers the same"
    ),
    ("_textio", "_TOML_WRITES"): (
        "a generation counter: `_incpath` compares it only for change, so a "
        "value left by an earlier command cannot be mistaken for a write"
    ),
    ("_report", "_gating"): (
        "zeroed by `_report.reset`, which its one reader (`apply`) calls "
        "before it counts"
    ),
    ("_object", "_DOC_ROOT_OVERRIDE"): SCOPED,
    ("_object", "_FRAGMENT_ROOT_OVERRIDE"): SCOPED,
    ("_object", "_REPLAYED_CFG"): SCOPED,
    ("_config", "_SCRATCH_WRITES"): SCOPED,
    ("_config", "_REPLAY_MANIFEST"): SCOPED,
    ("_config", "_DEFERRED"): SCOPED,
    ("_object", "_DEFERRED_REGEN"): SCOPED,
    ("_undo", "_active"): SCOPED,
    ("_undo", "_awaiting_root"): SCOPED,
    ("_links", "_root"): SCOPED,
    ("_links", "_made"): SCOPED,
    ("_links", "_hooked"): (
        "the interpreter's audit hook is installed: Python cannot remove "
        "one, so forgetting it would install a second (gh-2947)"
    ),
    ("__init__", "globals()"): (
        "the lazy `__version__` and re-exports: jm's install, the same in "
        "every process, and a failed version lookup is not kept (gh-1166)"
    ),
    ("_perprocess", "_REGISTRY"): (
        "the registry itself: what is declared, not what was seen"
    ),
}


def _modules():
    """Every module of the package, as (dotted name below it, path).

    A ``.py`` is a module when every directory from it up to the package
    has an ``__init__.py``: the templates and examples jm copies into a
    project are not, and run in that project's process, not jm's.
    """
    for path in sorted(_PKG.rglob("*.py")):
        rel = path.relative_to(_PKG)
        dirs = [_PKG.joinpath(*rel.parts[:i]) for i in range(len(rel.parts))]
        if not all((d / "__init__.py").is_file() for d in dirs):
            continue
        yield ".".join(rel.with_suffix("").parts), path


def _decorator_name(node: ast.expr) -> str:
    """``cache`` for ``@functools.cache``, ``@cache`` or ``@cache()``."""
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _module_bindings(tree: ast.Module) -> "dict[str, ast.AST]":
    """Every name a module binds at its top level, to its statement."""
    bound: "dict[str, ast.AST]" = {}
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        for t in targets:
            if isinstance(t, ast.Name):
                bound[t.id] = node
    return bound


def _class_bindings(tree: ast.Module) -> "dict[str, ast.AST]":
    """Every class-body binding, as ``Class.name`` -> its statement.

    A value-less annotation (``x: int``) binds nothing: a dataclass field
    is per instance, and an instance is not the process.
    """
    bound: "dict[str, ast.AST]" = {}
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for node in cls.body:
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets = [node.target]
            else:
                continue
            for t in targets:
                if isinstance(t, ast.Name):
                    bound[f"{cls.name}.{t.id}"] = node
    return bound


def _resolve(module: str, level: int, name: "str | None") -> str:
    """The dotted module an import in *module* names, below the package.

    ``from . import x`` in ``_context._parse`` is ``_context``; a
    ``from just_makeit._keys import x`` is ``_keys``. A package is its
    ``__init__`` in `_modules`, so the dotted name of one ends there.
    """
    if level:
        here = module.split(".")[:-1]
        base = here[: len(here) - (level - 1)]
    else:
        base = []
        if name is not None:
            parts = name.split(".")
            if parts[0] != "just_makeit":
                return ""
            name = ".".join(parts[1:]) or None
    return ".".join([*base, *(name.split(".") if name else [])])


def _imports(tree: ast.Module, module: str) -> "dict[str, tuple[str, str]]":
    """Each local alias an import binds, anywhere in *tree* (a lazy import
    inside a function counts), as ``alias -> (module, name)``.

    ``name`` is ``""`` when the alias is the module itself and the
    imported name otherwise. Whether *module* is one of the package's is
    for the caller to ask: ``from . import x`` may name either.
    """
    out: "dict[str, tuple[str, str]]" = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                target = _resolve(module, 0, a.name)
                if target and a.asname:
                    out[a.asname] = (target, "")
        elif isinstance(node, ast.ImportFrom):
            target = _resolve(module, node.level, node.module)
            if (
                node.level == 0
                and not target
                and node.module != ("just_makeit")
            ):
                continue
            for a in node.names:
                out[a.asname or a.name] = (target, a.name)
    return out


def _mutated(node: ast.AST) -> "ast.expr | None":
    """The expression whose contents *node* changes in place, or None.

    A `_MUTATORS` call on it, a subscript store or delete into it, or an
    attribute rebound on it (``f.cache = {}``, ``mod.NAME = v``).
    """
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _MUTATORS
    ):
        return node.func.value
    if isinstance(node, ast.Subscript) and isinstance(
        node.ctx, (ast.Store, ast.Del)
    ):
        return node.value
    if isinstance(node, ast.Attribute) and isinstance(
        node.ctx, (ast.Store, ast.Del)
    ):
        return node
    return None


#: What a method's first parameter and a module's own class name stand for
#: when the class attribute is reached through them.
_SELF_NAMES = frozenset({"cls", "self"})


def _scan(
    tree: ast.Module, module: str = "", modules: "frozenset[str]" = frozenset()
) -> "dict[tuple[str, str], ast.AST]":
    """Every process memo one module makes: ``(module, name)`` -> what.

    A module-level name is a memo when a function mutates it in place (a
    `_MUTATORS` call, or a subscript store or delete) without having a
    local of that name, or declares it ``global``; a function is one when
    a `_CACHES` decorator keeps its results; and a module whose function
    stores into ``globals()`` is one, under the name ``globals()``.
    Mutation in module-level code is construction, not memory, and is not
    counted.

    Three more shapes keep the same memory under another spelling, and
    are found (gh-2826):

    - a class attribute a method changes through ``cls``, ``self`` or the
      class's own name, as ``Class.name``;
    - an attribute of a module-level function (``f._cache = {}``,
      ``f._cache[k] = v``), as ``f.attr``;
    - another module's name changed through an alias -- ``_keys._SEEN.add``
      after ``from . import _keys``, or ``S.add`` after ``from ._keys import
      _SEEN as S`` -- which is that module's memo, so it is reported under
      ITS name (``module`` of the key is the owner, found only when
      *modules* names it).
    """
    bound = _module_bindings(tree)
    classes = _class_bindings(tree)
    imports = _imports(tree, module)
    funcs = {
        n.name
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    found: "dict[tuple[str, str], ast.AST]" = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if any(_decorator_name(d) in _CACHES for d in fn.decorator_list):
            found[(module, fn.name)] = fn
        declared = set()
        local = {
            a.arg
            for a in (
                *fn.args.posonlyargs,
                *fn.args.args,
                *fn.args.kwonlyargs,
            )
        }
        for node in ast.walk(fn):
            if isinstance(node, ast.Global):
                declared.update(node.names)
            elif isinstance(node, ast.Name) and isinstance(
                node.ctx, ast.Store
            ):
                local.add(node.id)
        for node in ast.walk(fn):
            target = _mutated(node)
            if target is None:
                continue
            rebind = isinstance(node, ast.Attribute)
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "globals"
            ):
                found[(module, "globals()")] = node
            name = None
            if isinstance(target, ast.Name) and not rebind:
                name = target.id
                if name in bound and (name in declared or name not in local):
                    found[(module, name)] = bound[name]
                elif name in imports and name not in local:
                    owner, attr = imports[name]
                    if owner in modules and attr:
                        found[(owner, attr)] = node
            elif isinstance(target, ast.Attribute):
                holder, attr = target.value, target.attr
                if not isinstance(holder, ast.Name):
                    continue
                for cls in _classes_named(classes, holder.id, attr):
                    # `self.x = v` makes an instance attribute; only a
                    # call or a store INTO `self.x` changes the class's.
                    if rebind and holder.id == "self":
                        continue
                    found[(module, cls)] = classes[cls]
                if holder.id in funcs and holder.id not in local:
                    found[(module, f"{holder.id}.{attr}")] = node
                if holder.id in imports and holder.id not in local:
                    owner, sub = imports[holder.id]
                    if sub:
                        owner = f"{owner}.{sub}" if owner else sub
                    if owner in modules:
                        found[(owner, attr)] = node
        for name in declared & bound.keys():
            found[(module, name)] = bound[name]
    return found


def _closure_state(tree: ast.Module) -> "dict[str, dict[str, ast.AST]]":
    """Each module-level function's closure-held state: ``{function:
    {local: the nested function that changes it}}``.

    A nested function changes a local of the function around it when it
    declares it ``nonlocal``, calls a `_MUTATORS` method on it or stores
    or deletes a subscript of it, having no local of that name. Such a
    local lives as long as the nested function does: one call of the
    outer, unless the outer ran at import and handed the nested one back
    (`_closure_memos` asks that).
    """
    out: "dict[str, dict[str, ast.AST]]" = {}
    for outer in tree.body:
        if not isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        owned = {
            n.id
            for n in ast.walk(outer)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        for inner in ast.walk(outer):
            if inner is outer or not isinstance(
                inner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
            ):
                continue
            own = {
                n.id
                for n in ast.walk(inner)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
            }
            own.update(
                a.arg
                for a in (
                    *inner.args.posonlyargs,
                    *inner.args.args,
                    *inner.args.kwonlyargs,
                )
            )
            for node in ast.walk(inner):
                if isinstance(node, ast.Nonlocal):
                    names = set(node.names)
                else:
                    target = _mutated(node)
                    names = (
                        {target.id}
                        if isinstance(target, ast.Name)
                        and not isinstance(node, ast.Attribute)
                        and target.id not in own
                        else set()
                    )
                for name in names & owned:
                    out.setdefault(outer.name, {})[name] = inner
    return out


def _import_time_calls(
    tree: ast.Module, module: str, modules: "frozenset[str]"
) -> "set[tuple[str, str]]":
    """What the module calls, or decorates with, while it is imported, as
    ``(module, function)``: the statements outside any function body (a
    function's decorators and defaults still run), resolved through the
    module's own names and its imports."""
    imports = _imports(tree, module)
    pending = list(tree.body)
    seen: "set[tuple[str, str]]" = set()

    def resolve(func: ast.expr) -> None:
        if isinstance(func, ast.Call):
            func = func.func
        if isinstance(func, ast.Name):
            if func.id in imports:
                owner, attr = imports[func.id]
                seen.add((owner, attr))
            else:
                seen.add((module, func.id))
        elif isinstance(func, ast.Attribute) and isinstance(
            func.value, ast.Name
        ):
            if func.value.id in imports:
                owner, sub = imports[func.value.id]
                owner = f"{owner}.{sub}" if owner and sub else owner or sub
                seen.add((owner, func.attr))

    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                resolve(d)
            pending.extend(node.args.defaults)
            continue
        if isinstance(node, ast.Call):
            resolve(node.func)
        pending.extend(ast.iter_child_nodes(node))
    return {(o, f) for o, f in seen if o in modules}


def _classes_named(
    classes: "dict[str, ast.AST]", holder: str, attr: str
) -> "list[str]":
    """The class attributes ``holder.attr`` can name: ``cls.attr`` and
    ``self.attr`` stand for any class that binds ``attr``, ``Class.attr``
    for that class alone."""
    if holder in _SELF_NAMES:
        return [k for k in classes if k.endswith(f".{attr}")]
    key = f"{holder}.{attr}"
    return [key] if key in classes else []


def _declared(node: ast.AST) -> bool:
    """Whether the binding *node* goes through `per_process`."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return any(
            _decorator_name(d) == "per_process" for d in node.decorator_list
        )
    value = getattr(node, "value", None)
    return (
        isinstance(value, ast.Call)
        and _decorator_name(value.func) == "per_process"
    )


def _memos_of(
    trees: "dict[str, ast.Module]",
) -> "dict[tuple[str, str], ast.AST]":
    """Every process memo of the modules *trees* (dotted name -> parsed)."""
    names = frozenset(
        n
        for m in trees
        for n in (m, m.removesuffix(".__init__").removesuffix("__init__"))
        if n
    )
    out = {}
    foreign = {}
    for module, tree in trees.items():
        for key, node in _scan(tree, module, names).items():
            (out if key[0] == module else foreign)[key] = node
    for (owner, name), node in foreign.items():
        # Another module's name changed through an alias is THAT module's
        # memo: the statement that binds it is what says whether declared.
        home = trees.get(owner) or trees.get(f"{owner}.__init__")
        bound = _module_bindings(home) if home is not None else {}
        out.setdefault((owner, name), bound.get(name, node))
    # A closure's state outlives a call when the function that made the
    # closure ran at import: the decorator, or the factory a module-level
    # name was assigned from. Then it is process memory like any other,
    # named ``function.local`` in the module that defines the function.
    ran = {
        call
        for module, tree in trees.items()
        for call in _import_time_calls(tree, module, names)
    }
    for module, tree in trees.items():
        for func, held in _closure_state(tree).items():
            home = module.removesuffix(".__init__").removesuffix("__init__")
            if (module, func) in ran or (home, func) in ran:
                for local, node in held.items():
                    out[(module, f"{func}.{local}")] = node
    return out


def _memos() -> "dict[tuple[str, str], ast.AST]":
    return _memos_of(
        {
            module: ast.parse(path.read_text(encoding="utf-8"))
            for module, path in _modules()
        }
    )


_MEMOS = _memos()
_DECLARED = sorted(k for k, node in _MEMOS.items() if _declared(node))


def test_the_scan_is_armed():
    """It finds the memos gh-2244 was about, now declared -- and the
    warning set they became. A scan that found nothing would pass every
    other test here."""
    assert ("_report", "_SAID") in _DECLARED
    assert ("_incpath", "_CFG_CACHE") in _DECLARED
    assert ("_object", "_MEMBER_DOC_CACHE") in _DECLARED
    assert ("_pythons", "_jm_metadata") in _MEMOS
    assert ("_undo", "_active") in _MEMOS


def test_the_scan_finds_each_shape():
    """A mutated set, a subscript store, a ``global`` and a cache are each
    found; a local of the same name and import-time construction are not."""
    tree = ast.parse(
        "import functools\n"
        "SAID = set()\nTABLE = {}\nCOUNT = 0\nBUILT = []\nSHADOW = set()\n"
        "BUILT.append(1)\n"
        "def a(x):\n    SAID.add(x)\n"
        "def b(k):\n    TABLE[k] = 1\n"
        "def c():\n    global COUNT\n    COUNT += 1\n"
        "def d():\n    SHADOW = set()\n    SHADOW.add(1)\n"
        "def g(v):\n    globals()['LAZY'] = v\n"
        "@functools.lru_cache(maxsize=None)\ndef e():\n    return 1\n"
    )
    found = sorted(name for _, name in _scan(tree, "m", frozenset({"m"})))
    assert found == ["COUNT", "SAID", "TABLE", "e", "globals()"]


#: Synthetic modules for the shapes a module-level name does not cover
#: (gh-2826): module name -> source. `owner` holds the state; `user` reaches
#: it through each spelling of an alias; `shapes` keeps its own memory as a
#: class attribute, a function attribute and a closure.
_OTHER_SHAPES = {
    "owner": (
        "SEEN = set()\nALIASED = set()\nFLAG = None\nUNTOUCHED = set()\n"
        "def make():\n    held = []\n    def note(x):\n"
        "        held.append(x)\n    return note\n"
    ),
    "user": (
        "from . import owner\nfrom .owner import ALIASED as S\n"
        "def a(x):\n    owner.SEEN.add(x)\n"
        "def b(x):\n    S.add(x)\n"
        "def c():\n    owner.FLAG = 1\n"
        "def d():\n    from . import owner as o\n    o.SEEN.clear()\n"
        "note = owner.make()\n"
    ),
    "shapes": (
        "import functools\n"
        "class K:\n    _by_cls = set()\n    _by_self = []\n"
        "    _by_name = {}\n    _rebound = None\n    names: list\n"
        "    def __init__(self):\n        self.items = []\n"
        "        self.names = []\n"
        "    @classmethod\n    def a(cls, x):\n        cls._by_cls.add(x)\n"
        "    def b(self, x):\n        self._by_self.append(x)\n"
        "        self.items.append(x)\n        self.names.append(x)\n"
        "    def c(self, x):\n        K._by_name[x] = 1\n"
        "    @classmethod\n    def d(cls):\n        cls._rebound = 1\n"
        "def f(x):\n    return x\n"
        "def g(k):\n    f.cache = {}\n    f.table[k] = 1\n"
        "def other():\n    def inner():\n        pass\n"
        "    inner.cache = {}\n"
        "def memoize(fn):\n    cache = {}\n    count = 0\n"
        "    def inner(x):\n        nonlocal count\n"
        "        count += 1\n        cache[x] = fn(x)\n"
        "    return inner\n"
        "@memoize\ndef h(x):\n    return x\n"
        "def per_call():\n    out = []\n    def add(x):\n"
        "        out.append(x)\n    return add\n"
        "per_call_result = None\n"
    ),
}


def test_the_scan_finds_the_other_shapes():
    """A class attribute, a function attribute, another module's name
    reached through each spelling of an alias, and a closure that ran at
    import are each found (gh-2826); an instance attribute, a closure
    nobody ran at import and a name nothing changes are not."""
    trees = {m: ast.parse(src) for m, src in _OTHER_SHAPES.items()}
    found = sorted(_memos_of(trees))
    assert found == [
        ("owner", "ALIASED"),
        ("owner", "FLAG"),
        ("owner", "SEEN"),
        ("owner", "make.held"),
        ("shapes", "K._by_cls"),
        ("shapes", "K._by_name"),
        ("shapes", "K._by_self"),
        ("shapes", "K._rebound"),
        ("shapes", "f.cache"),
        ("shapes", "f.table"),
        ("shapes", "memoize.cache"),
        ("shapes", "memoize.count"),
    ]


def test_every_process_memo_is_declared_or_explained():
    undeclared = sorted(
        k
        for k, node in _MEMOS.items()
        if not _declared(node) and k not in _NOT_PER_PROCESS
    )
    assert not undeclared, (
        f"module state a function changes, neither declared per process "
        f"nor explained: {undeclared}. If a new jm process would start it "
        f"empty, declare it -- `x = per_process(set())` from "
        f"`just_makeit._perprocess` -- so `run_cli` empties it between "
        f"commands (gh-2244). Otherwise add it to `_NOT_PER_PROCESS` here "
        f"with why a new process would see the same thing."
    )
    stale = sorted(
        k for k in _NOT_PER_PROCESS if k not in _MEMOS or _declared(_MEMOS[k])
    )
    assert not stale, f"_NOT_PER_PROCESS names what is not there: {stale}"


def _import(module: str):
    """The module `_modules` named *module*, a package by its ``__init__``."""
    dotted = f"just_makeit.{module}".removesuffix(".__init__")
    return importlib.import_module(dotted)


def _fill(state) -> None:
    if isinstance(state, dict):
        state["gh-2244 sentinel"] = None
    elif isinstance(state, set):
        state.add("gh-2244 sentinel")
    elif isinstance(state, list):
        state.append("gh-2244 sentinel")
    else:
        pytest.fail(f"no way to fill a {type(state).__name__}: add one")


def _ids(keys) -> "list[str]":
    return [f"{module}.{name}" for module, name in keys]


@pytest.mark.parametrize("module,name", _DECLARED, ids=_ids(_DECLARED))
def test_run_cli_starts_each_declared_memo_empty(module, name, tmp_path):
    state = getattr(_import(module), name)
    _fill(state)
    assert run_cli("--version", cwd=tmp_path).returncode == 0
    assert not state, f"{module}.{name} survived into the next command"


_SCOPED = sorted(k for k, why in _NOT_PER_PROCESS.items() if why == SCOPED)


#: Commands that together reach every scope a SCOPED row is reset by.
#: `_undo.guard` resets `_undo._active` and `_undo._awaiting_root`: a
#: creating command refused before it writes, one that succeeds, and a
#: mutating one that succeeds each leave it a different way. `apply`'s
#: replay context managers reset the rest (`_config._DEFERRED`,
#: `_REPLAY_MANIFEST`, `_SCRATCH_WRITES`, `_object._DEFERRED_REGEN`). A
#: command that opens neither (`--version`) checks nothing (gh-2852).
#: Each row: id, the commands in order, the last one's exit code, and a
#: phrase its stderr must hold (so a refusal is the expected one).
_SCOPED_RUNS = (
    (
        "refused new",
        (("new", "p"), ("new", "p")),
        1,
        "already exists and is not empty",
    ),
    ("new", (("new", "p"),), 0, ""),
    ("mutating", (("new", "p"), ("object", "g")), 0, ""),
    ("apply", (("new", "p"), ("object", "g"), ("apply",)), 0, ""),
    # `status` replays through `_apply.run` with its own override of the
    # fragment root, set by `status` itself from ANOTHER module.
    ("status", (("new", "p"), ("object", "g"), ("status",)), 0, ""),
    # `apply` refused part-way through its replay: `deferred_save` and
    # `deferred_module_regen` put their memo back in an `except` branch
    # that only a refusal reaches.
    (
        "refused apply",
        (
            ("new", "p"),
            ("object", "g"),
            ("property", "g", "level", "--type", "double"),
            ("_edit",),
            ("apply",),
        ),
        1,
        "Drop writable",
    ),
)


def _make_level_a_writable_buffer(root: Path) -> None:
    """The `_edit` step: declare property `level` both a buffer field and
    writable, a pair `apply` refuses while it replays the manifest."""
    frag = root / "objects" / "g.toml"
    text = frag.read_text(encoding="utf-8")
    anchor = 'name = "level"\n'
    assert text.count(anchor) == 1, text
    frag.write_text(
        text.replace(anchor, anchor + 'buf_field = "gain"\nwritable = true\n'),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "runs,last_rc,says",
    [(r, rc, says) for _, r, rc, says in _SCOPED_RUNS],
    ids=[i for i, _, _, _ in _SCOPED_RUNS],
)
@pytest.mark.parametrize("module,name", _SCOPED, ids=_ids(_SCOPED))
def test_scoped_state_is_put_back_by_a_command(
    module, name, tmp_path, runs, last_rc, says
):
    """What `SCOPED` claims: after a command, the initial value is back --
    after each way out of each scope that resets a row, not only after a
    command that enters none of them."""
    node = _MEMOS[(module, name)]
    initial = ast.literal_eval(node.value)

    def cwd(argv: "tuple[str, ...]") -> Path:
        # `new` runs beside the project; every other verb runs inside it.
        return tmp_path if argv[0] == "new" else tmp_path / "p"

    *setup, last = runs
    for argv in setup:
        if argv == ("_edit",):
            _make_level_a_writable_buffer(tmp_path / "p")
            continue
        r = run_cli(*argv, cwd=cwd(argv))
        assert r.returncode == 0, (argv, r.stdout + r.stderr)
    r = run_cli(*last, cwd=cwd(last))
    assert r.returncode == last_rc, (last, r.stdout + r.stderr)
    assert says in r.stderr, (last, r.stderr)
    mod = _import(module)
    assert getattr(mod, name) == initial


_NOTICE = "no longer does anything"


def _windows_project(tmp_path: Path) -> Path:
    assert run_cli("new", "p", cwd=tmp_path).returncode == 0
    root = tmp_path / "p"
    manifest = root / "just-makeit.toml"
    text = manifest.read_text(encoding="utf-8")
    assert text.count("[project]\n") == 1
    manifest.write_text(
        text.replace(
            "[project]\n", '[project]\nplatforms = ["linux", "windows"]\n'
        ),
        encoding="utf-8",
    )
    return root


def test_a_warning_one_call_printed_the_next_prints_again(tmp_path):
    """The issue's contract: every call reads like a fresh ``jm``."""
    root = _windows_project(tmp_path)
    first = run_cli("status", cwd=root)
    second = run_cli("status", cwd=root)
    assert _NOTICE in first.stderr, first.stdout + first.stderr
    assert _NOTICE in second.stderr, second.stdout + second.stderr


def test_one_command_still_says_it_once(tmp_path):
    """Within one process the memory is kept: `apply` loads the manifest
    for the real tree and again for its temp scaffold."""
    root = _windows_project(tmp_path)
    r = run_cli("apply", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (r.stdout + r.stderr).count(_NOTICE) == 1, r.stdout + r.stderr
