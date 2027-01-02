"""_glue.py — regenerate a component's Python glue from the manifest.

The ``_ext.c`` binding and the ``.pyi`` stub are *derived*: every fact needed
to rebuild them lives in ``just-makeit.toml``. Any command that changes one of
those facts has to re-render both, and before this module each such command
carried its own copy of the assembly chain.

That duplication is the known failure mode in this codebase, not a
hypothetical one: gh-446 was a real bug where one renderer of the property
stubs learned something the other never did, and the two silently diverged.
Adding a third copy for ``jm warning`` (gh-481) would have been the same trap,
so the chain lives here once and its callers pass a manifest.

Sacred files are never touched here — ``_core.h``/``_core.c`` hold
hand-written algorithm code and are only ever spliced, never re-rendered.
"""

from __future__ import annotations

from . import _inflight
from . import _textio

from pathlib import Path

from . import _borrow
from . import _config as C
from . import _enumc
from . import _incpath as INC
from . import _procglobal
from . import _record
from . import _report
from ._context._parse import _build_ml_doc
from ._docstring import class_import_line
from . import _context as Ctx
from . import _render as R
from . import _stubs as S
from ._builtins import (
    builtin_owned_members,
    overridden_builtin_slots,
    unowned_slots,
)
from ._init import (
    _make_component_ctx,
    standalone_extra_include,
)


def component_ctx(
    cfg: dict, object_name: str, pkg: str, root: "Path | None" = None
) -> dict:
    """Assemble the full render context for a component, from the manifest.

    Every ``make_*_ctx`` builder that feeds ``COMPONENT_EXT_C`` /
    ``COMPONENT_PYI`` is chained here in dependency order — ``make_step_ctx``
    and the diagnostics builders read slots the earlier ones produced, so the
    order matters.

    Parameters
    ----------
    cfg : dict
        The loaded manifest. Sole source of truth; nothing is read from disk.
    object_name : str
        Component id, e.g. ``acq``.
    pkg : str
        Python package name, from ``[project] name``.
    root : Path or None
        Project root, when the caller has one. The single exception to the
        manifest-only contract above, and it is here because gh-994's question
        — did the built-in or the declared method end up owning
        ``<comp>_reset`` — is settled by what was *written* into a create-only
        file, not by anything the manifest records. Omitted, no member is
        treated as built-in-owned, which is the behaviour every project
        without a colliding method name has anyway.

    Returns
    -------
    dict
        Context ready for ``R.render()``. Every slot the templates reference
        is present, including the ones that resolve empty.
    """
    # gh-1208: a synthesized doctest must name the module segment when the
    # component lives in one. The manifest records membership one way, so
    # ask it here; "" for a standalone object leaves the line unchanged.
    # gh-2054: the segment is the module's PACKAGE, which is its id only
    # while it declares no `package`.
    _module_dir = C.module_package_resolved(cfg, C.module_of(cfg, object_name))
    state_vars_list = C.state_vars(cfg, object_name)
    arg_type_ = C.arg_type(cfg, object_name)
    return_type_ = C.return_type(cfg, object_name)

    ctx = _make_component_ctx(object_name, cfg)
    # gh-1651: the class name comes from the seed, which resolves the
    # manifest's `class_name` -- not recomputed here. This line computed the
    # default instead, and `jm apply` registered `--class-name Renamed` as
    # `Named`.
    Component = ctx["Component"]
    ctx.update(
        {
            "package": pkg,
            "PACKAGE": pkg.upper(),
            "project": pkg.replace("_", "-"),
            "project_underscore": pkg,
            "version": C.project_version(cfg),
            # The slot `make_step_ctx` reads, as `_object` seeds it.
            "module_dir": _module_dir,
            **INC.ctx_slots(cfg),
        }
    )
    ctx.update(Ctx.make_sample_ctx(arg_type_, return_type_))
    ctx.update(
        Ctx.make_state_ctx(
            object_name,
            Component,
            state_vars_list,
            array_args=C.array_args(cfg, object_name),
            no_state=C.is_no_state(cfg, object_name),
            init_params=C.init_params(cfg, object_name),
            # gh-1066: everything below reaches the SACRED HEADER through
            # `_object.run` and reached this render through nothing, so a
            # re-render dropped it. The header kept `create(a)` while the
            # binding it is compiled against went back to `create(a, derived)`
            # -- two files jm owns, disagreeing, and `jm status --check`
            # reporting `OK` because each matches its own re-render.
            #
            # Only reachable via a command that re-renders glue without
            # re-running the object scaffold: `jm error`, `jm warning`,
            # `jm property`, `jm view`. That is why a plain
            # scaffold-then-edit-then-apply looked fine and the bug needed a
            # second declaration to show up.
            #
            # Kept as an explicit list rather than a **kwargs splat so that a
            # key added to `make_state_ctx` fails loudly here instead of
            # silently defaulting -- which is the failure this comment is
            # about.
            init_post_parse_impl=C.init_post_parse(cfg, object_name),
            opaque_fields=C.opaque_fields(cfg, object_name),
            opaque_state=C.is_opaque_state(cfg, object_name),
            no_ctor_names=C.no_ctor_names(cfg, object_name),
            create_fn=C.object_create_fn(cfg, object_name),
            # gh-2552: and the constructor's trailing `const char **why`,
            # for the same reason -- it is in the header's create().
            create_why=C.object_create_why(cfg, object_name),
            # gh-542: the glue render is exactly the pass that used to
            # silently reinstate a hand-removed reset() binding.
            no_reset=C.is_no_reset(cfg, object_name),
            # gh-1882: whose reset() body it is.
            reset_impl=bool(Ctx.declared_reset_impl(cfg, object_name)),
            # gh-676/gh-644: the built-ins derive from the header too. Without
            # this the standalone generators never saw doc_blocks at all, so a
            # hand-written @brief on <obj>_reset/_step/_steps reached the
            # module .pyi and nothing else.
            doc_blocks=cfg.get(object_name, {}).get("_doc_blocks", {}),
            csym=ctx["csym"],
            # gh-1761: an array state field's `set_<name>` str_hint.
            str_hints=C.state_str_hints(cfg, object_name),
        )
    )
    ctx.update(Ctx.make_perf_ctx(C.is_perf(cfg)))
    ctx.update(
        Ctx.make_step_ctx(
            ctx,
            arg_type_,
            return_type_,
            no_step=C.is_no_step(cfg, object_name),
            # gh-2401: the three shape inputs `_init.run` renders the
            # object's first binding with. `controllable` is the one the
            # binding shows: without it every member verb (`jm property`,
            # `jm warning`, ...) rewrote `steps()` without the per-call
            # override, calling a `<comp>_steps()` the header declares
            # with one more argument -- a binding that does not compile,
            # and `status --check` clean, because the replay re-renders
            # through here too.
            mutable=C.is_mutable(cfg, object_name),
            delegate=C.step_delegates(cfg, object_name),
            controllable=C.controllable_state_vars(cfg, object_name),
            doc_blocks=cfg.get(object_name, {}).get("_doc_blocks", {}),
        )
    )
    # gh-994: computed BEFORE make_methods_ctx, which blanks some of the very
    # slots the comparison reads (gh-131's `builtin_reset_decl`). Applied
    # after, so the built-in's glue goes only once the method's is in place.
    _override_slots = overridden_builtin_slots(
        object_name,
        C.resolved_methods(cfg, object_name),
        ctx,  # gh-2889
    )
    _owned = (
        builtin_owned_members(root, cfg, object_name, ctx)
        if root is not None
        else frozenset()
    )
    # gh-3157: the records another module of the project defines, which this
    # binding imports; its stub imports the class where it declared one.
    _rec_imports = C.record_imports(
        cfg, C.module_of(cfg, object_name), object_name
    )
    ctx["pyi_object_imports"] = ctx.get("pyi_object_imports", "") + "".join(
        f"{ln}\n" for ln in _record.pyi_imports(_rec_imports)
    )
    ctx.update(
        Ctx.make_methods_ctx(
            object_name,
            Component,
            C.methods(cfg, object_name),
            pkg=pkg,
            module_dir=_module_dir,
            py_create_args=ctx.get("py_create_args", ""),
            no_state=C.is_no_state(cfg, object_name),
            serializable=C.is_serializable(cfg, object_name),
            # Enrich standalone method docstrings from the header's Doxygen just
            # like the module path (_object.build_component_ctxs) — seeded on cfg
            # by the root-having callers (regenerate_standalone / jm method /
            # apply); absent -> {} -> the generic name-based stub, unchanged.
            doc_blocks=cfg.get(object_name, {}).get("_doc_blocks", {}),
            codecs=C.codecs(cfg),
            builtin_members=_owned,
            enums=C.enums(cfg),  # gh-1021
            records=C.record_scope(cfg, object_name),  # gh-1405, gh-2889
            record_imports=_rec_imports,  # gh-3157
            properties=C.properties(cfg, object_name),  # gh-1426
            csym=ctx["csym"],
            exclusive=C.is_exclusive(cfg, object_name),  # gh-3073
            no_reset=C.is_no_reset(cfg, object_name),  # gh-3197
            extra_methods=C.extra_methods(cfg, object_name),  # gh-1997
            # gh-2470
            set_state_status_errors=C.set_state_status_errors(
                cfg, object_name
            ),
        )
    )
    for _slot in unowned_slots(_override_slots, _owned):
        ctx[_slot] = ""
    # gh-1021: every [[enum]] this type indexes, emitted ONCE above the three
    # C slots that reference them (a method parameter's lookup lands in
    # `extra_methods_c`, a property getter's in `getset_def`).
    ctx.update(
        Ctx.make_enum_tables_ctx(
            object_name,
            Component,
            C.methods(cfg, object_name),
            C.properties(cfg, object_name),
            enums=C.enums(cfg),
        )
    )
    # gh-2344: the enum values this object's `.so` publishes as module
    # attributes. The C adds them in its PyInit_; the stub declares them.
    _pub = ctx.get("enum_publish_entries") or []
    ctx["enum_publish"] = _enumc.publish_c(_pub)
    # Opened by a blank line, as `pyi_records` is: the slot follows the
    # imports (or a record class), and the formatter wants one between.
    ctx["pyi_enum_publish"] = "\n" + _enumc.publish_pyi(_pub) if _pub else ""
    ctx.update(
        Ctx.make_properties_ctx(
            object_name,
            Component,
            C.properties(cfg, object_name),
            frozenset(n for n, _, _ in state_vars_list),
            # gh-519: the [[enum]] SSOT, so a property's `enum = "<name>"`
            # decodes to its string on the Python side instead of leaking the
            # raw int.
            enums=C.enums(cfg),
            # Enrich standalone property docstrings from the getter's @brief,
            # same as the module path (_object); absent -> generic, unchanged.
            doc_blocks=cfg.get(object_name, {}).get("_doc_blocks", {}),
            codecs=C.codecs(cfg),
            csym=ctx["csym"],
        )
    )
    # gh-481: declared warnings. Re-rendered from the manifest on every pass,
    # which is the whole point — a hand-patched PyErr_WarnEx in this file was
    # silently lost the moment anything regenerated it.
    ctx.update(
        Ctx.make_warnings_ctx(
            object_name, Component, C.warnings(cfg, object_name)
        )
    )
    # gh-482: translate this component's create() failure. Undeclared yields
    # the historical MemoryError block, so nothing changes for existing
    # projects.
    ctx.update(
        Ctx.make_errors_ctx(
            object_name,
            C.create_error(cfg, object_name),
            C.create_error_message(cfg, object_name),
            create_fn=C.object_create_fn(cfg, object_name),
            csym=ctx["csym"],
            why=C.object_create_why(cfg, object_name),  # gh-2552
            errno=C.create_errno(cfg, object_name),  # gh-3208
        )
    )
    Ctx.release_create_ctx(ctx, C.object_create_nogil(cfg, object_name))
    Ctx.errno_create_ctx(
        ctx,
        C.create_errno(cfg, object_name),
        C.destroy_spec(cfg, object_name),
        C.methods(cfg, object_name),
    )
    # gh-541/gh-544: the declared destructor contract. Regenerated from the
    # manifest on every pass — the hand-written close()/__exit__ this replaces
    # was silently dropped by exactly this render.
    ctx.update(
        Ctx.make_destroy_ctx(
            object_name,
            ctx["ComponentW"],
            C.destroy_spec(cfg, object_name),
            C.methods(cfg, object_name),
            class_name=C.class_name(cfg, object_name) or "",
            # gh-1323: pair the destructor with the declared creator.
            create_fn=C.object_create_fn(cfg, object_name) or "",
            csym=ctx["csym"],
            lends=_borrow.lends(cfg, object_name),
            properties=C.properties(cfg, object_name),
        )
    )
    _inflight.name_gone(ctx, C.destroy_name(cfg, object_name))
    ctx.update(
        Ctx.make_stream_ctx(
            object_name,
            Component,
            ctx["ComponentW"],
            methods=C.methods(cfg, object_name),
            arg_type=arg_type_,
            return_type=return_type_,
            **C.stream_options(cfg, object_name),
        )
    )

    init_params = C.init_params(cfg, object_name)
    # Class docstring via the one shared builder (identical to the module .pyi
    # path), so the two generators never drift. doc_blocks carry the sacred
    # header's create() @brief/@param; they are seeded on cfg by callers that
    # have `root` (regenerate_standalone below, and jm method/apply) — absent,
    # this falls back to {} and the generic "<Component> component." summary,
    # byte-identical to the pre-unification template.
    from . import _stubs as _S

    # gh-805 §F: the declared failure surface, from the one derivation every
    # class-docstring producer shares. Both faces below take it.
    _cls_raises, _cls_warns = _S.class_diagnostics(cfg, object_name)
    # gh-901: per-choice enum docs, from the same header read.
    _cls_enums = C.enum_choice_docs(
        cfg, cfg.get(object_name, {}).get("_doc_blocks", {})
    )
    # The class docstring's inputs, once: the `.pyi` block and the runtime
    # `tp_doc` below are the same text (gh-642), so they read one tuple.
    _doc_args = (
        object_name,
        Component,
        state_vars_list,
        C.is_no_state(cfg, object_name),
        init_params,
        class_import_line(pkg, Component, _module_dir),
        ctx.get("py_create_args", ""),
    )
    _reset = Ctx.manifest_reset_is_authors(cfg, object_name)
    _doc_kw = dict(
        doc_blocks=cfg.get(object_name, {}).get("_doc_blocks", {}),
        manifest_doc=cfg.get(object_name, {}).get("doc", ""),
        state_docs=C.state_docs(cfg, object_name),
        create_fn=C.object_create_fn(cfg, object_name),
        raises=_cls_raises,
        warns=_cls_warns,
        enum_choices=_cls_enums,
        csym=ctx["csym"],
        readback_vars=_S.class_state_vars(cfg, object_name),
        ctor_names=ctx["ctor_names"],
        array_args=C.array_args(cfg, object_name),
    )
    ctx["class_docstring"] = _S.class_docstring_block(
        *_doc_args, custom_reset=_reset, **_doc_kw
    )
    # gh-644/gh-676: the runtime class docstring -- the whole class block the
    # .pyi beside it carries (gh-642) -- whenever anything in it is authored.
    # Only then: an unconditional override would rewrite the seeded default,
    # and `jm object` renders this file without doc_blocks while `jm apply`
    # renders it with them. `class_doc_authored` asks the builder itself
    # whether the authored inputs change the block, so a documented init
    # param or state field counts as a summary does (gh-2401, the gh-1177
    # question), and jm's own scaffold Doxygen, which changes nothing,
    # does not.
    if _S.class_doc_authored(*_doc_args, custom_reset=_reset, **_doc_kw):
        ctx["tp_doc"] = _build_ml_doc(
            _S.class_runtime_doc(*_doc_args, custom_reset=_reset, **_doc_kw)
        )
    # gh-1117: a STANDALONE object's own `.so` is its own extension module,
    # so the rendezvous for any process-global core it links belongs in its
    # `PyInit_`. An object inside a module contributes a fragment with no
    # `PyInit_` at all; the aggregator carries the block for those, which is
    # why this keys on the component name rather than on `module`.
    ctx["procglobal"] = _procglobal.rendezvous_c(cfg, object_name)
    # gh-1264: create and register a single=true method's structseq type at
    # module init instead of lazily inside the method (which never told the
    # module it existed). `make_methods_ctx` already computed WHICH ones;
    # this is the one place that turns that list into the two C slots the
    # standalone template splices — the `stream_type_ready` line above it is
    # the one that already needed the "blank when empty" trick this copies.
    _rec_ready, _rec_add = R.record_registration_c(
        ctx.get("record_registrations") or [], imports=_rec_imports
    )
    ctx["record_type_ready"] = "\n".join(_rec_ready)
    ctx["record_add_object"] = "\n".join(_rec_add) + "\n" if _rec_add else ""
    # gh-1270: this object's own `.so` is its own namespace (gh-1268), so
    # unlike the module aggregator there is no cross-component list to
    # gather — every record this object could collide with is already in
    # `record_registrations`.
    for _msg in _record.doc_conflict(ctx.get("record_registrations") or []):
        _report.warn(_msg)
    return ctx


def regenerate_standalone(
    root: Path, cfg: dict, object_name: str, pkg: str
) -> None:
    """Re-render a standalone object's ``_ext.c`` and ``.pyi`` in place.

    Both writes are create-if-exists: a component whose files have not been
    materialised yet is left alone rather than half-written, so this is safe
    to call on a manifest-only component (``jm apply`` is what materialises).
    The gh-1361 link-check table is rewritten from the binding just written,
    and the gh-1404 element contract from the manifest (gh-1984).

    Every verb that changes a standalone object's members re-renders it
    through here -- `jm property`, `jm warning` and `jm error` on the way in,
    and `jm remove` of any of them (or of a method) on the way out
    (gh-1978). A second copy of this sequence in `_remove` wrote the binding
    and never the table, so a removed method's symbol stayed in
    ``test_<comp>_symbols.c``: `status --check` failed on the tree
    `jm remove` had just written, and the C test stopped linking once the
    author deleted the body as the remove told them to.

    The C benchmark is not re-rendered here, by any verb: it is the
    author's (gh-1987).
    """
    # Seed the sacred header's create() Doxygen (filtered of jm's own scaffold
    # boilerplate) so component_ctx can enrich the class docstring — it is
    # manifest-only by contract and has no `root`. Absent header -> {} -> the
    # generic summary. This mirrors the module path (_object.build_component_ctxs
    # seeds the same key) so a header-authored @brief/@param survives every
    # standalone regen instead of reverting to the generic stub.
    from ._object import _load_doc_blocks

    cfg.setdefault(object_name, {})["_doc_blocks"] = _load_doc_blocks(
        root, object_name, cfg
    )
    ctx = component_ctx(cfg, object_name, pkg, root)
    # gh-543: component_ctx is manifest-only by contract, so the on-disk probe
    # for a hand-written extra belongs here, in the caller that has `root`.
    ctx["extra_include"] = standalone_extra_include(
        root, object_name, C.extra_methods(cfg, object_name)
    )

    # gh-2843: each re-render asks the question a module member's writes
    # ask; a file `status_allow` names is the author's, as `apply` keeps it.
    from ._object import kept

    ext_c = INC.src_path(root, object_name, cfg) / f"{object_name}_ext.c"
    if ext_c.exists() and not C.may_write_module_file(cfg, None, root, ext_c):
        kept(ext_c)
    elif ext_c.exists():
        _textio.write_text(ext_c, R.render(R.COMPONENT_EXT_C, ctx))
        print(f"  update  {ext_c}")

    pyi_path = root / "src" / pkg / f"{object_name}.pyi"
    if pyi_path.exists() and not C.may_write_module_file(
        cfg, None, root, pyi_path
    ):
        kept(pyi_path)
    elif pyi_path.exists():
        old_pyi = pyi_path.read_text(encoding="utf-8")
        new_pyi = R.render_component_pyi(ctx)
        # gh-428: preserve any manual_stub method's hand-written text across
        # the otherwise-blind regen above.
        _textio.write_text(
            pyi_path,
            S._splice_manual_stub_bodies(cfg, old_pyi, new_pyi, path=pyi_path),
        )
        print(f"  update  {pyi_path}")
    # gh-1361: the link-check table follows the binding it was derived from.
    from . import _linkcheck

    _linkcheck.write_held(root, cfg, object_name)
    # gh-1984: and the element contract (gh-1404), as the module re-render
    # writes it for every member, so a verb that changes a member gets it
    # whichever kind of object that is. `jm remove` used to write it itself
    # after calling this (gh-1978).
    from . import _invariants

    _invariants.sync(root, cfg, object_name, pkg)


def regenerate(
    root: Path, cfg: dict, object_name: str, module: str | None, pkg: str
) -> None:
    """Re-render a component's glue, module-aware.

    A module object shares one ``_ext.c`` with its siblings, so the whole
    aggregate is rebuilt; a standalone object owns its own.
    """
    if module:
        from ._object import _regenerate_module

        _regenerate_module(root, cfg, module, pkg)
    else:
        regenerate_standalone(root, cfg, object_name, pkg)
