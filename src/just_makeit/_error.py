"""_error.py — ``just-makeit error`` command (gh-482).

Declares how a component's ``create()`` failure reports to Python.

``create()`` returning NULL is the only failure channel C has, so it carries
every reason a component can refuse to construct: out of memory, yes — but
also an invalid parameter combination, an unsatisfiable constraint, a
physically impossible configuration. jm reported all of them as
``MemoryError``, which for anything but an allocation failure is simply false:
a caller passing bad parameters got ``MemoryError: acq_create returned NULL``
when the truth was a ``ValueError``. That is misleading in a traceback and
uncatchable the way a caller would naturally reach for it.

jm already gets this right for everything it validates itself — enum choices
and array shapes raise ``ValueError``. It was only the C-side refusal, the one
case where the *component* knows why it failed, that got flattened.

This is a translation fix, not a new hook: C can already signal failure, jm was
just mistranslating it on arrival. Pure glue — no sacred file is touched.

Known limit, inherent to the design: NULL is NULL. With ``create_error``
declared, *every* create() failure reports as that category, including a
genuine allocation failure. Distinguishing reasons needs an err out-param on
``create()``, which changes the C API in the sacred ``_core.h``/``_core.c`` and
requires the component to set the code itself — deliberately out of scope; see
the ``gh-482-errors-wip`` branch.
"""

from __future__ import annotations

import sys
from pathlib import Path

from . import _config as C
from . import _csym as CSYM
from . import _glue
from . import _links as LK


def run(
    root: Path,
    object_name: str,
    category: str,
    message: str,
    *,
    module: str | None = None,
    view: str = "",
    why: "bool | None" = None,
) -> None:
    """Declare `object_name`'s create()-failure translation.

    Parameters
    ----------
    root : Path
        Project root (the directory holding ``just-makeit.toml``).
    object_name : str
        Component whose ``create()`` failure is being translated.
    category : str
        A name from `C.ERROR_CATEGORIES`, e.g. ``ValueError``.
    message : str
        Text for the raised exception.
    module : str, optional
        Owning module, for a module object.
    view : str, optional
        Target a view's OWN translation (``[[<obj>.views]]``'s ``create_error``)
        instead of the object's (gh-580). Requires `module` — views are a
        module-object feature. Without this, a view inherits whatever the parent
        declares, which is usually what you want; declare a view's own only when
        its extra constructor parameters deserve their own wording.
    why : bool or None, optional
        ``create_why`` (gh-2552): the constructor takes a trailing
        ``const char **why`` and a refusal raises *category* with the
        sentence it wrote there, *message* when it wrote none. Written with
        the translation it needs, so a manifest never holds one without the
        other. ``None`` (the CLI) leaves the key as declared; it is
        manifest-only, since it changes the sacred create() signature.

    Notes
    -----
    Re-running replaces the previous declaration rather than accumulating one:
    there is a single failure channel, so there is a single translation.
    """
    cfg_path = root / C.FILENAME
    if not LK.exists(
        cfg_path, LK.check("whether a path run asks about is there")
    ):
        print(
            f"error: no {C.FILENAME} found in {root}.\n"
            "Run 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    if category not in C.ERROR_CATEGORIES:
        supported = ", ".join(sorted(C.ERROR_CATEGORIES))
        print(
            f"error: unsupported --category '{category}'.\n"
            f"Supported: {supported}",
            file=sys.stderr,
        )
        sys.exit(1)

    if not message:
        print(
            "error: --message is required — an exception with no text is no"
            " better than the MemoryError it replaces.",
            file=sys.stderr,
        )
        sys.exit(1)

    cfg = C.load(root)

    # gh-963: the manifest already records which module owns this object,
    # so `--module` is a confirmation rather than the only way jm can know.
    # Without this the branch below fell through to the standalone path on a
    # module-owned object: the verb wrote the C stub, never touched the
    # module's binding fragment, printed `Done!`, and left a project that
    # compiles and imports with the member missing from the class.
    module = C.resolve_module(cfg, object_name, module)

    all_comps = C.components(cfg)
    if module:
        if object_name not in C.module_objects(cfg, module):
            print(
                f"error: object '{object_name}' not found in module"
                f" '{module}'.",
                file=sys.stderr,
            )
            sys.exit(1)
    elif object_name not in all_comps:
        print(
            f"error: object '{object_name}' not found. Available: {all_comps}",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-2116: before anything is written. `apply` writes nothing of
    # a `no_generate` module, so a member declared there would reach
    # none of its files; the verb rewrote them instead.
    from . import _regenerate

    _regenerate.refuse_hand_written_member(
        cfg, module, f"declare a create() error on '{object_name}'"
    )

    # gh-580: --view targets a view's OWN translation rather than the object's.
    # A view is module-only, so --module is required — same shape as
    # `jm warning --view` (gh-509).
    if view:
        if not module:
            print(
                f"error: object '{object_name}' is standalone, so it cannot have a\n"
                "  view — views are a module-object feature (gh-504). "
                "Move the object into a\n  module, or drop --view.",
                file=sys.stderr,
            )
            sys.exit(1)
        v = C._find_view(cfg, object_name, view)
        if v is None:
            print(
                f"error: no view '{view}' on object '{object_name}'.",
                file=sys.stderr,
            )
            sys.exit(1)
        previous = v.get("create_error", "")
        C.set_view_create_error(cfg, object_name, view, category, message)
        table = v
    else:
        previous = C.create_error(cfg, object_name)
        C.set_create_error(cfg, object_name, category, message)
        table = cfg[object_name]
    if why is not None:
        if why:
            table["create_why"] = True
        else:
            table.pop("create_why", None)
    C.save(root, cfg)

    verb = "replacing" if previous else "adding"
    target = (
        f"view '{view}' of '{object_name}'" if view else f"'{object_name}'"
    )
    print(
        f"just-makeit: {verb} create() error translation on {target}"
        f" -> {category}" + (f" in module '{module}'" if module else "")
    )
    if previous and previous != category:
        print(f"  (was {previous})")
    print()
    print(f"  update  {cfg_path}")

    _glue.regenerate(root, cfg, object_name, module, C.project_name(cfg))

    if category != "MemoryError":
        # Name the constructor this translation actually covers: a view is
        # backed by its own create_fn, not <object>_create.
        cfn = (
            v["create_fn"]
            if view
            else CSYM.create_name(CSYM.stem(cfg, object_name))
        )
        print()
        print(
            f"Note: every {cfn}() failure now reports as"
            f" {category},\n      including a genuine allocation failure."
            " create() returning NULL\n      cannot distinguish them."
        )
