"""_view.py — `just-makeit view`: a second Python class over one C core (gh-504).

A *view* exposes a second Python class (its ``class_name``) over an existing
module object's generated C core: it shares ``<component>_state_t`` and the
parent's ``_core.c``, differing only in its C constructor (``create_fn``), its
own ``init_params``, and an optionally-trimmed property surface
(``exclude_properties``). The parent's methods are shared as-is (v1).

This generator persists a ``[[<obj>.views]]`` entry, scaffolds a stub for the
view's ``create_fn`` into the sacred core so the module still compiles out of
the box (the user fills in the alternate constructor's body), and regenerates
the module glue. Views are a module-object feature only.

The view's class may live in another object module than its parent's
(gh-2516): ``--module`` names where the class lives, recorded as the entry's
``module`` key when it differs from the parent's. That module's aggregator
includes the view's fragment, its stub declares the class, its
``__init__.py`` re-exports it and its extension links the parent's core;
the parent's C core stays where it is.

The ``create_fn`` stub is the parent's core's too, unless the view names
``create_core`` (gh-2681): an object of the view's own module, whose core
then declares and defines the constructor. A general parent is not handed an
application's constructor that way -- the name in its header, and a call
into the module that depends on it in its core.
``_config.view_module`` is the one answer to where a view lives, and
``_config.view_create_core`` to where its constructor does.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from . import _config as C
from . import _context as Ctx
from . import _incpath as INC
from . import _csym as CSYM
from . import _ctorsig
from ._init import _inject_decls_into_core_h, _inject_includes_into_core_h
from ._libwiring import dep_core_libs
from ._method import _append_to_core_c
from ._object import (
    _regenerate_module,
    _view_frag_id,
    refuse_stale_fragment,
)


def _fail(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def ctors_of(
    cfg: dict, object_name: str, view: dict
) -> "list[tuple[str, str]]":
    """``(name, C parameter list)`` of every constructor *view* calls.

    The view's ``create_fn`` first, then the ones its init-params pick per
    call: a dtype dispatch's ``real_create_fn`` and an ``optional`` array's
    ``create_fn``. An object's are declared and stubbed beside ``create()``
    (gh-1827); a view's were not, so its binding called a function nothing
    declared and the extension did not compile (gh-2951).

    The one rendering of them: `run` injects each into the sacred header
    and stubs it in ``_core.c``, `apply` and `remove` name them, and
    `_ctorsig.drift` compares the ``create_fn`` one against the header
    (gh-1076). A view's own ``create_why`` (gh-2552) is the trailing
    parameter of each.

    Examples
    --------
    >>> view = {"class_name": "V", "create_fn": "o_v", "init_params": [
    ...     {"name": "x", "type": "float[]", "optional": True,
    ...      "create_fn": "o_v_with"}]}
    >>> for ctor in ctors_of({"project": {"name": "p"}, "o": {}}, "o", view):
    ...     print(ctor)
    ('o_v', 'void')
    ('o_v_with', 'size_t x_len, const float *x')
    """
    vctx = Ctx.make_state_ctx(
        object_name,
        view["class_name"],
        C.state_vars(cfg, object_name),
        # gh-3005: the list the binding's call is rendered from.
        **C.view_ctor_inputs(cfg, object_name, view),
        csym=CSYM.stem(cfg, object_name),
        # gh-1882: the parent's reset(); only `create_params` is read here.
        reset_impl=bool(Ctx.declared_reset_impl(cfg, object_name)),
    )
    return [
        (view["create_fn"], vctx["create_params"]),
        *vctx.get("alt_create_params", {}).items(),
    ]


def stranded_ctors(root: Path, cfg: dict) -> "list[str]":
    """The view constructors still named where ``create_core`` moved them.

    A view that gains ``create_core`` (gh-2681) after its ``create_fn`` was
    scaffolded into the parent's core leaves that prototype and stub
    behind: ``apply`` adds the constructor to the new core, so the function
    is then defined twice and the link fails -- or, spelled under the new
    core's stem, ``c_prefix``'s collision check refuses with advice to
    rename it, when the copy to delete is the parent's. One sentence per
    parent file that still names it, saying which to move.

    Read off the real tree: ``apply`` replays into a scratch one, where the
    parent's core never held it. Only a file-scope declaration or definition
    counts (`_ctorsig.signatures`), so a comment or a call naming it does not.
    """
    out = []
    for parent in C.components(cfg):
        for v in C.views(cfg, parent):
            home = C.view_create_core(cfg, parent, v)
            if home == parent:
                continue
            files = (
                INC.core_h(root, parent, cfg),
                INC.src_path(root, parent, cfg) / f"{parent}_core.c",
            )
            for fn, _params in ctors_of(cfg, parent, v):
                for f in files:
                    if not f.is_file():
                        continue
                    text = f.read_text(encoding="utf-8", errors="replace")
                    # A declaration or definition, never a mention: headers
                    # cross-reference constructors in their Doxygen prose
                    # ("built by fn()"), and that is not a copy to move.
                    if any(s.name == fn for s in _ctorsig.signatures(text)):
                        out.append(
                            f"{f.relative_to(root).as_posix()} still names "
                            f"`{fn}`, the constructor of view "
                            f"'{v['class_name']}', which create_core = "
                            f"{home!r} puts in {home}'s core. Move its "
                            f"declaration to {home}_core.h and its body to "
                            f"{home}_core.c (or delete jm's stub), then "
                            "apply again"
                        )
    return out


def run(
    root: Path,
    object_name: str,
    class_name: str,
    module: str | None,
    create_fn: str,
    init_params: list | None = None,
    exclude_properties: list[str] | None = None,
    exclude_methods: list[str] | None = None,
    doc: str = "",
    create_error: str | None = None,
    create_error_message: str | None = None,
    create_why: bool = False,
    create_nogil: bool = False,
    create_errno: "bool | None" = None,
    create_filename: "str | None" = None,
    create_core: str = "",
    init_post_parse: str = "",
    from_apply: bool = False,
) -> None:
    # gh-625's audit: a view's class name is not just a Python identifier —
    # `_view_frag_id` lowercases it into the fragment's filename (gh-504), so
    # an invalid one lands in a path as well as in the header and the stub.
    _msg = C.validate_name(class_name, "view class")
    if _msg:
        _fail(_msg)
    cfg_path = root / C.FILENAME
    if not cfg_path.exists():
        _fail(
            f"no {C.FILENAME} found in {root}.\nRun 'just-makeit new' first."
        )

    cfg = C.load(root)

    # Views are a module-object feature (v1): the multi-type module machinery
    # registers the extra class; a standalone object's single-type .so does
    # not. The parent is found by name -- an object belongs to at most one
    # module -- and `--module` names where the VIEW's class lives (gh-2516):
    # the parent's module, or another object module. Every invocation
    # written before gh-2516 named the parent's, so it means what it always
    # did.
    if not module:
        _fail("'view' requires --module (views are a module-object feature).")
    parent_module = C.module_of(cfg, object_name)
    if not parent_module:
        _fail(f"object '{object_name}' not found in module '{module}'.")
    # gh-2116: a view's create() is injected into its parent's sacred
    # header and stubbed in its `_core.c`, which a `no_generate` module's
    # object keeps by hand -- whichever module the view's class lives in.
    from . import _regenerate

    _regenerate.refuse_hand_written_member(
        cfg,
        C.hand_written_module(cfg, object_name),
        f"add view '{class_name}' over '{object_name}'",
    )
    if module not in C.modules(cfg):
        _fail(
            f"module '{module}' not found (the view's class lives in a "
            f"declared module). Known: {sorted(C.modules(cfg))}"
        )
    if module != parent_module and (
        C.module_kind(cfg, module) or C.is_no_generate_module(cfg, module)
    ):
        _fail(
            f"module '{module}' is a `kind` or `no_generate` module; a view "
            "registers its class in an object module's generated aggregator."
        )
    mod_objs = C.module_objects(cfg, module)

    # The view's class name must be unique among every class the module
    # already exposes (each object's class_name and every view it registers,
    # its own objects' and other modules' alike, gh-2516) -- they collide on
    # the PyModule_AddObject key and the generated C symbols otherwise.
    taken: set[str] = set()
    for o in mod_objs:
        taken.add(C.resolved_class_name(cfg, o))
    for _parent, v in C.module_views(cfg, module):
        taken.add(v["class_name"])
    if class_name in taken:
        _fail(
            f"class name '{class_name}' is already used in module "
            f"'{module}'. Pick a distinct name."
        )
    # gh-2516: and among the parent's own views, wherever they live. A
    # fragment is tied back to its view by the lowercased class name among
    # the parent's views (`_view_frag_id`), so two of one parent's views in
    # different modules must not share it.
    for v in C.views(cfg, object_name):
        if v["class_name"].lower() == class_name.lower():
            _fail(
                f"'{object_name}' already has a view '{v['class_name']}' "
                f"(in module '{C.view_module(cfg, object_name, v)}'). Pick "
                "a distinct name."
            )

    if not create_fn:
        _fail("--create-fn is required (the view's C constructor).")
    # The parent's ACTUAL constructor, not the default-derived name. gh-509
    # lets an object back its `tp_init` with a differently named C function
    # (`acq_create_continuous`, where `acq_create` does not exist), and this
    # check never learned about it: it compared against `<obj>_create` while
    # its own message claimed to be comparing against the parent's. Under an
    # override that made `<obj>_create` the one name a view could not use,
    # even though it was no longer the parent's -- which blocks the shape
    # where the general constructor is the base and the specialised one is
    # the flavor (gh-1277).
    parent_create = C.object_create_name(cfg, object_name)
    if create_fn == parent_create:
        _fail(
            f"--create-fn must differ from the parent's "
            f"'{parent_create}' — a view exists to build from a "
            f"different constructor."
        )

    # v1 does not support a view over a parent that uses per-array-arg
    # dtype-dispatch or optional-array init-params: those paths embed
    # `<component>_create` directly in the arg-parse block and blank
    # create_line, so the view's create_fn would be silently ignored.
    for p in C.init_params(cfg, object_name):
        # (name, type, default, default_raw, real_type, real_create_fn,
        #  optional, create_fn, required, doc)
        if p[4] or p[5] or p[6] or p[7]:
            _fail(
                f"object '{object_name}' uses dtype-dispatch / optional-array "
                f"init-params; views over such objects are not supported yet."
            )

    # gh-2681: the object whose core owns the constructor. Only an object
    # of the module the class lives in: that module's extension is the one
    # that calls it, and what it links (`_libwiring`) is what resolves it.
    # And only one that already depends on the parent with `link = true`,
    # which is what includes the parent's header (the state type the
    # prototype returns) and links the parent's core into its C test.
    # Naming the parent itself is the default spelled out; it is recorded
    # as absent, so the manifest has one spelling of it.
    if create_core == object_name:
        create_core = ""
    if create_core:
        if create_core not in mod_objs:
            _fail(
                f"--create-core '{create_core}' is not an object of module "
                f"'{module}', where view '{class_name}' lives. Known: "
                f"{sorted(mod_objs)}"
            )
        # gh-2954: the one reader -- a `test_only` link neither includes
        # the parent's header nor links its core into the extension.
        linked = C.dep_link_libs(C.depends_on_raw(cfg, create_core))
        if dep_core_libs([object_name])[0] not in linked:
            _fail(
                f"--create-core '{create_core}' must depend on the view's "
                f"parent with a link, so its core sees "
                f"'{CSYM.stem(cfg, object_name)}_state_t' and links what "
                f"builds it. Add to [{create_core}]:\n"
                f'  depends_on = [{{ name = "{object_name}", link = true }}]'
            )

    # Normalise init_params (CLI tuples or apply-replay dicts) to stored dicts.
    ip_dicts: list[dict] = []
    for p in init_params or []:
        if isinstance(p, dict):
            ip_dicts.append(dict(p))
        else:
            ip_dicts.append(C.init_param_tuple_to_dict(p))

    # gh-2681: a constructor the parent's core still holds, from before
    # the view named create_core, would be defined twice.
    _stranded = stranded_ctors(
        root,
        {
            **cfg,
            object_name: {
                **cfg.get(object_name, {}),
                "views": [
                    {
                        "class_name": class_name,
                        "create_fn": create_fn,
                        "create_core": create_core,
                        # gh-2951: its dispatch constructors too.
                        "init_params": ip_dicts,
                    }
                ],
            },
        },
    )
    if _stranded:
        _fail("\n".join(_stranded))

    # gh-2926: a class whose wrapper struct would be CPython's, refused
    # before the constructor is scaffolded.
    CSYM.refuse_reserved(
        {
            **cfg,
            object_name: {
                **cfg.get(object_name, {}),
                "views": [
                    *C.views(cfg, object_name),
                    {"class_name": class_name},
                ],
            },
        }
    )

    prop_names = {p["name"] for p in C.properties(cfg, object_name)}
    exclude_properties = list(exclude_properties or [])
    for ep in exclude_properties:
        if ep not in prop_names:
            _fail(
                f"--exclude-property '{ep}' is not a property of "
                f"'{object_name}'. Known: {sorted(prop_names)}"
            )

    method_names = {m["name"] for m in C.methods(cfg, object_name)}
    exclude_methods = list(exclude_methods or [])
    for em in exclude_methods:
        if em not in method_names:
            _fail(
                f"--exclude-method '{em}' is not a method of "
                f"'{object_name}'. Known: {sorted(method_names)}"
            )

    # gh-1983: a fragment a removed view of this name left is kept, and
    # would bind the new class through the old one's C.
    refuse_stale_fragment(
        root,
        cfg,
        module,
        _view_frag_id({"class_name": class_name}),
        f"view '{class_name}'",
    )

    pkg = C.project_name(cfg)
    print(
        f"just-makeit: adding view '{class_name}' over '{object_name}' "
        f"in module '{module}'"
    )
    print()

    # Scaffold the view's constructor into the sacred core so the module still
    # compiles out of the box. The signature is derived from the view's own
    # init_params (falling back to the parent's), exactly as the parent's
    # <comp>_create() signature is; the body is an IMPLEMENT stub the user
    # fills in with the alternate construction.
    view_entry: dict = {"class_name": class_name}
    # gh-2516: recorded only when the class lives away from its parent, so a
    # same-module view's manifest entry is exactly what it always was.
    if module != parent_module:
        view_entry["module"] = module
    view_entry["create_fn"] = create_fn
    if create_core:
        view_entry["create_core"] = create_core
    if doc:
        view_entry["doc"] = doc
    if ip_dicts:
        view_entry["init_params"] = ip_dicts
    if exclude_properties:
        view_entry["exclude_properties"] = exclude_properties
    if exclude_methods:
        view_entry["exclude_methods"] = exclude_methods
    # gh-1017: the view's OWN create()-failure translation (gh-580). `None`
    # means undeclared, and an undeclared view INHERITS the parent's at render
    # time — so an explicit "" (the deliberate opt-out back to MemoryError)
    # must stay distinguishable from absence, which a falsy check would lose.
    # Only `jm apply`'s replay passes these; the CLI verb is `jm error --view`.
    if create_error is not None:
        view_entry["create_error"] = create_error
    if create_error_message is not None:
        view_entry["create_error_message"] = create_error_message
    # gh-2552: the view's create_fn takes a trailing `const char **why`.
    # Manifest-only, like the pair above; the view's own, never inherited.
    if create_why:
        view_entry["create_why"] = True
    # gh-3204: the view's create_fn runs with the GIL released. The same.
    if create_nogil:
        view_entry["create_nogil"] = True
    # gh-3208: inherited, so an explicit "no" is kept as written.
    if create_errno is not None:
        view_entry["create_errno"] = create_errno
    if create_filename is not None:
        view_entry["create_filename"] = create_filename
    # gh-2401: the view's own `tp_init` snippet (`_config.
    # view_init_post_parse`). Manifest-only, so only the replay passes it.
    if init_post_parse:
        view_entry["init_post_parse"] = init_post_parse

    # gh-1591: the view constructs the PARENT's state, named by its stem.
    csym = CSYM.stem(cfg, object_name)
    ctors = ctors_of(cfg, object_name, view_entry)

    # gh-2681: declared and defined by the core that owns it -- the
    # parent's, or the `create_core` named above.
    home = create_core or object_name
    core_h = INC.core_h(root, home, cfg)
    # gh-3001: its header first gains what the prototype's types come from:
    # the view's params' `header`s (`param_headers`, which reads them once
    # the view is in the manifest) and, for a `create_core`, its depends_on
    # includes, the parent's among them.
    C.add_view(cfg, object_name, view_entry)
    included = _inject_includes_into_core_h(
        core_h,
        home,
        C.depends_on_raw(cfg, home),
        extra=C.param_header_types(cfg, home),
        root=root,
    )
    protos = [f"{csym}_state_t *{fn}({params});" for fn, params in ctors]
    declared = _inject_decls_into_core_h(
        core_h, home, protos, family=C.core_family(cfg, home)
    )
    if included or declared:
        print(f"  update  {core_h}")

    core_c = INC.src_path(root, home, cfg) / f"{home}_core.c"
    for fn, params in ctors if core_c.exists() else []:
        core_text = core_c.read_text(encoding="utf-8")
        # Idempotent: _append_to_core_c blindly appends, so only add the
        # stub when this constructor is not already defined (re-run / apply
        # replay).
        if re.search(r"\b" + re.escape(fn) + r"\s*\(", core_text):
            continue
        # gh-1857: every parameter waits for the author, and says so.
        unread = _ctorsig.suppress_unread(params)
        stub = (
            f"{csym}_state_t *\n"
            f"{fn}({params})\n"
            f"{{\n"
            f"    /* <<IMPLEMENT>>: build the state for the "
            f"{class_name} view. */\n"
            f"{unread + chr(10) if unread else ''}"
            f"    return NULL;\n"
            f"}}\n"
        )
        _append_to_core_c(core_c, stub)

    C.save(root, cfg)
    print(f"  update  {cfg_path}")

    # The parent's module: it regenerates every module registering one of
    # its objects' views, this one included (gh-2516).
    _regenerate_module(root, cfg, parent_module, pkg)
