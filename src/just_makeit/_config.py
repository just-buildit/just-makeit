"""
_config.py — read/write just-makeit.toml project configuration.

Format
------
[project]
name = "my_project"
version = "0.1.0"

[[engine.state]]
name = "rate"
type = "float"
default = "1.0f"

[[parser.state]]
name = "depth"
type = "int32_t"
default = "8"
"""

from __future__ import annotations

from . import _textio
from . import _links as LK
from ._report import Refusal

import keyword as _keyword
import copy as _copy
import datetime as _dt
import fnmatch as _fnmatch
import re as _re
import sys as _sys

# gh-838: the ordered init-param field list lives in `_keys`, beside the
# validator that already knew those key names. Two lists — one saying which
# keys are legal and one saying which get written — is precisely how
# `capsule` and `header` came to be accepted by the first and dropped by the
# second. `_keys` imports only `_report`, so this is not a cycle.
from ._keys import FUNCTION_KEYS as _FUNCTION_KEYS
from ._keys import COMPOSER_OWNED_PTR_KEYS as _COMPOSER_OWNED_PTR_KEYS
from ._keys import INIT_PARAM_FIELDS as _INIT_PARAM_FIELDS
from ._keys import MODULE_KEYS_BY_KIND as _MODULE_KEYS_BY_KIND
from ._keys import PROPERTY_KEYS as _PROPERTY_KEYS
from ._keys import STATE_KEYS as _STATE_KEYS

# gh-2120: the one reading of a flag, defined beside the keys it reads and
# the load refusal that keeps every other spelling from reaching it.
from ._keys import truthy as _truthy

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

from . import _types as _T
from . import _incpath as INC
from ._keys import is_set

FILENAME = "just-makeit.toml"

# Increment this whenever a new migration is added to _upgrade.py.
CURRENT_SCHEMA = 9


#: gh-2947: a fragment directory that cannot be read is not one without
#: fragments, which would drop what they declare and say nothing.
_INCLUDED = LK.needs("the fragments the manifest includes")


def _resolve_includes(root: Path, includes: list[str]) -> list[Path]:
    """Expand `include` entries (globs and explicit paths, relative to root)
    into a de-duplicated, sorted list of fragment files."""
    seen: set[Path] = set()
    out: list[Path] = []
    for entry in includes:
        if any(c in entry for c in "*?["):
            matches = LK.glob(root, entry, why=_INCLUDED)
        else:
            matches = [root / entry]
            if not LK.exists(matches[0], _INCLUDED):
                raise FileNotFoundError(
                    f"include not found: {entry} (relative to {root})"
                )
        for p in matches:
            if p not in seen:
                # A link to a directory matches `objects/*.toml` as any
                # name does, and reading it ends in `IsADirectoryError`.
                if p.is_dir():
                    what = (
                        "a symlink to a directory"
                        if p.is_symlink()
                        else "a directory"
                    )
                    _refuse(
                        [
                            f"{p} is {what}, and the `include` entry"
                            f" {entry!r} reads it as a manifest fragment."
                            " Remove it, or narrow the entry so it names"
                            " TOML files only."
                        ]
                    )
                seen.add(p)
                out.append(p)
    return out


def manifest_files(root: Path) -> list[Path]:
    """The manifest and the fragment files its ``include`` names.

    The one answer to "which files ARE the manifest", for every reader
    that walks them: ``upgrade`` rewrites them, ``_csym`` respells them, and
    ``status`` counts them as files jm owns although no replay renders them
    (gh-2299). A missing ``just-makeit.toml`` is left out, not an error.
    """
    main = root / FILENAME
    if not main.is_file():
        return []
    raw = load_manifest(root)
    return [main, *_resolve_includes(root, raw.get("include") or [])]


def _merge_fragment(cfg: dict, fragment: dict, source: Path) -> None:
    """Merge an included fragment into *cfg*.

    Top-level object sections are added. Under `[module]`, a fragment may
    declare a full `[module.X]` (the `modules/X.toml` layout) *or* only
    extend an existing module with `[[module.X.functions]]` (the
    `objects/*.toml` layout, where a per-object fragment contributes a
    module function). Function lists concatenate across fragments; every
    other module key is set once — a conflicting redefinition is an error,
    so a module declared in two places is caught rather than silently
    last-wins.
    """
    # gh-2974: a stray root key, named with the fragment that holds it,
    # ahead of the merge -- whose "already exists" for a second fragment
    # with the same stray key would advise `jm remove object`.
    stray = root_key_errors(fragment, source)
    if stray:
        _refuse(stray)
    for key, value in fragment.items():
        if key == "project":
            raise Refusal(
                f"{source}: [project] must live in the manifest, "
                f"not in an included fragment."
            )
        if key == "module":
            for mod, mod_data in (value or {}).items():
                dest = cfg.setdefault("module", {}).setdefault(mod, {})
                if not isinstance(mod_data, dict):
                    continue
                for mk, mv in mod_data.items():
                    if mk == "functions":
                        dest.setdefault("functions", []).extend(mv)
                    elif mk in dest and dest[mk] != mv:
                        raise Refusal(
                            f"{source}: [module.{mod}].{mk} conflicts with an "
                            f"earlier definition — a module's config belongs "
                            "in exactly one place (modules/"
                            f"{module_paths(mod).cname}.toml)."
                        )
                    else:
                        dest[mk] = mv
            continue
        if key in cfg:
            raise Refusal(
                f"{source}: '{key}' already exists. "
                f"Run `jm remove object {key}` first, "
                f"or rename the object in the fragment."
            )
        cfg[key] = value


def load_manifest(root: Path) -> dict:
    """Read the manifest without resolving `include`. Use this when you
    need to inspect or modify the manifest itself; consumers wanting the
    merged project should call `load`."""
    path = root / FILENAME
    if not path.exists():
        return {}
    with path.open("rb") as f:
        return tomllib.load(f)


#: Marks a ``[project] version`` that `load` resolved from ``pyproject.toml``
#: because the manifest omitted it (gh-1283). Private, and never written back:
#: the manifest keeps its silence, and `save` strips this key *and the value
#: it resolved* before writing.
#:
#: The strip is not optional. The writers drop the ``_`` marker, but the
#: resolved number is an ordinary ``version``, and `_dump` writes every key it
#: is handed (gh-2045) -- so without it the very first mutating command writes
#: the number back into the manifest, silently recreating the carrier this
#: feature exists to remove. That is the gh-999 failure exactly, and it is
#: answered the same way: what `load` unfolds, `save` folds back.
VERSION_DEFERRED_KEY = "_version_deferred"


def _pyproject_version(root: Path) -> "str | None":
    """``[project] version`` as ``pyproject.toml`` declares it, else None.

    Parsed rather than matched: ``^version = `` matches under any table, and
    a ``[tool.*]`` section carrying one would otherwise be read as the
    project's. `_projversion` reads the same file the same way, for the same
    reason.

    An unreadable or malformed file is not an error here. The caller's
    fallback is today's ``0.1.0`` default, which is what a project with no
    manifest version and no readable `pyproject.toml` already got.
    """
    try:
        with (root / "pyproject.toml").open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    got = data.get("project", {}).get("version")
    return got if isinstance(got, str) and got else None


def _resolve_deferred_version(cfg: dict, root: Path) -> None:
    """Fill in an omitted ``[project] version`` from ``pyproject.toml``.

    gh-1283. An absent version means **defer to `pyproject.toml`**, not
    "declare 0.1.0". Before this, omitting the key was indistinguishable from
    writing ``version = "0.1.0"``, so there was no way to say "the version
    lives in `pyproject.toml`, read it from there" — and a project that
    deleted the duplicate got a permanently red `status --check` reporting
    drift against a default it never wrote.

    Resolved HERE, in `load`, rather than threaded through the thirteen
    call sites of `project_version`, because `load` is the one place every
    reader passes through. A resolution behind some callers and not others is
    the half-wired shape `_expand_init_groups` documents one screen below --
    the PEP 723 app script would render the deferred version while
    `<pkg>_lib.c` rendered ``0.1.0``, and only one of them is checked.

    A manifest that *declares* a version keeps today's behaviour exactly, so
    every existing project is untouched and no new key is needed.
    """
    proj = cfg.get("project")
    if not isinstance(proj, dict) or "version" in proj:
        return
    got = _pyproject_version(root)
    if got is None:
        return
    proj["version"] = got
    proj[VERSION_DEFERRED_KEY] = True


def _unfold(cfg: dict, root: Path) -> "list[str]":
    """Apply every unfolding `load` does to a merged manifest, in place.

    gh-2846. `load` and `save` are a symmetric pair: what `load` unfolds,
    `save` folds back (the ``_without_*`` / ``_with_*`` calls in `save`), so
    the manifest on disk is always the author's declaration. A load served
    from `deferred_save`'s cache holds what `save` cached -- the FOLDED form
    -- and ran none of them, so it differed from a load of the same
    manifest from disk (gh-764's rule that it must not): an object's
    ``init_groups`` expanded to no ``init_params``, a template's instances
    were absent. One function, called by both paths, means a new unfolding
    added here reaches both, and ``tests/test_gh2846_*.py`` holds it to the
    folds `save` performs.

    In this order, each step reading the one before it: the templates (so
    an instance's own ``init_groups`` expand as a hand-declared
    component's do, gh-1310); a method's ``extra_args`` read as ``params``
    (gh-2208; after the templates, so an instance's rows are renamed too);
    every ``[[<obj>.init_groups]]`` row instantiated into ``init_params``
    (gh-999); an omitted ``[project] version`` read from ``pyproject.toml``
    (gh-1283).

    Returns
    -------
    list of str
        The ``extra_args`` / ``params`` refusals (`unify_params_synonym`);
        a template that cannot expand refuses here itself.
    """
    _expand_templates(cfg)
    synonym_errors = unify_params_synonym(cfg)
    _expand_init_groups(cfg)
    _resolve_deferred_version(cfg, root)
    return synonym_errors


def load(root: Path) -> dict:
    """Read the manifest and merge every included fragment into one dict
    (schema 6+). For a single-file project (no `include` key) the result
    is identical to `tomllib.load` of the manifest — full backward
    compatibility."""
    # gh-764: inside a `deferred_save()` scope the pending config has not
    # reached disk, so serve it from there — otherwise a replay step would read
    # back the state before its predecessor's write and silently lose it.
    if _DEFERRED is not None:
        pending = _DEFERRED.get(_deferral_key(root))
        if pending is not None:
            served = _copy.deepcopy(pending)
            # gh-2846: `save` cached the FOLDED form (the author's
            # declaration); unfold it as the disk path below does, through
            # the same function. The checks `load` runs after it were run on
            # the way in, by the load that produced what was saved.
            _unfold(served, root)
            return served
    cfg = load_manifest(root)
    includes = cfg.pop("include", None)
    if includes:
        for fragment_path in _resolve_includes(root, includes):
            with fragment_path.open("rb") as f:
                fragment = tomllib.load(f)
            _merge_fragment(cfg, fragment, fragment_path)
    # gh-2974: a top-level key that is neither a reserved section nor a
    # table refers to nothing. Refused first, after the fragments merge (a
    # fragment's root is checked too) and ahead of every reader, each of
    # which takes a component to be a table and called `.get` on a str.
    stray = root_key_errors(cfg)
    if stray:
        _refuse(stray)
    # gh-2120: every flag holds a value `_truthy` reads as meant, before
    # anything reads one -- an older jm's `streamable = "True"` read as
    # false, and `apply` dropped `stream()` and exited 0.
    from ._keys import default_errors, flag_errors

    bad_flags = flag_errors(cfg)
    if bad_flags:
        _refuse(bad_flags)
    # gh-2954: a dependency row jm cannot read must not silently ship.
    from ._keys import row_errors

    bad_rows = row_errors(cfg)
    if bad_rows:
        _refuse(bad_rows)
    # gh-2820: a default is C text; a TOML `true` on a bool field is
    # respelled `"true"` here, any other non-string refused, before a
    # reader calls `.strip()` on it.
    bad_defaults = default_errors(cfg)
    if bad_defaults:
        _refuse(bad_defaults)
    # gh-816: an unknown key is still accepted and still round-trips (gh-257);
    # it just no longer does so in silence. Here rather than in each command
    # because this is the one place every reader passes through, and a
    # wrong-kind key is worth reporting whichever command surfaced it. The
    # walk is deduplicated per process, so `apply` loading both the real tree
    # and its temp scaffold says each thing once.
    # gh-999: instantiate every `[[<obj>.init_groups]]` into real
    # `init_params`, HERE, before anything reads the merged manifest.
    #
    # `load` is the one place every reader passes through, which is the whole
    # reason the expansion lives here rather than in `C.init_params`. Ten
    # sites read `.get("init_params")` directly — the glue, the stubs, apply's
    # replay, the handle generator, `jm bind` — and an expansion behind one
    # accessor would reach some of them and not others. That is the shape this
    # repo keeps finding a half-wired feature in.
    # gh-2846: every unfolding, in one function the cached path runs too, so
    # a load from `deferred_save`'s cache and one from disk cannot differ.
    # Ahead of every check below, which read the unfolded manifest.
    synonym_errors = _unfold(cfg, root)
    if synonym_errors:
        _refuse(synonym_errors)
    # gh-1914: a name that refers to no declaration is refused rather than
    # dropped. After the unfolding, so a template's instances are checked,
    # and ahead of every check that reads what the name would have made.
    dangling = reference_errors(cfg)
    if dangling:
        _refuse(dangling)
    # gh-1310: after expansion, so a template's family keys are checked on
    # the instances they reach, each error naming one.
    family_errors = [
        e
        for comp in components(cfg)  # gh-2974: tables only
        for e in core_family_errors(comp, cfg[comp])
    ]
    if family_errors:
        _refuse(family_errors)
    # gh-1463: a misspelt `[module.X] platforms` entry would drop that
    # platform from the build in silence, so it stops here instead.
    from . import _modplatforms

    platform_errors = _modplatforms.errors(cfg)
    if platform_errors:
        _refuse(platform_errors)
    # gh-3133: a header the umbrella cannot include as asked.
    umbrella_errors = umbrella_include_errors(cfg)
    if umbrella_errors:
        _refuse(umbrella_errors)
    # gh-2064: a `[module.X] package` is joined onto `src/<pkg>/` as
    # written, so `../evil` landed outside the package; it stops here,
    # before any command writes.
    package_errors = module_package_errors(cfg)
    if package_errors:
        raise Refusal("\n".join(package_errors))
    # gh-2142: a component named for another module's cname writes into
    # that module's files; here, so `apply`'s replay of a hand-written
    # manifest and `status` refuse it as `jm object` / `jm module` do.
    clashes = namespace_errors(cfg)
    if clashes:
        _refuse(clashes)
    # gh-2927: a module member is a component, so an entry naming no table
    # refers to nothing -- and every reader built a default object for it.
    ghosts = member_table_errors(cfg)
    if ghosts:
        _refuse(ghosts)
    # gh-2215: a cycle of `object` init-param references leaks every object
    # in it and has no construction order. Here, so every command that
    # reads the manifest -- `status` included -- refuses it.
    cycles = object_ref_cycles(cfg)
    if cycles:
        raise Refusal("\n".join(cycles))
    # gh-2259: a generating source's delegated generator methods, asked
    # only of a manifest with a composer to ask about.
    if any(is_composer_module(cfg, m) for m in modules(cfg)):
        from ._composer import delegated_method_errors

        delegated_errors = delegated_method_errors(cfg)
        if delegated_errors:
            _refuse(delegated_errors)
        # gh-2753: a field `set_fn` on a field with no single value.
        from ._composer import set_fn_errors

        set_fn_errs = set_fn_errors(cfg)
        if set_fn_errs:
            _refuse(set_fn_errs)
        # gh-2908: factories with no discriminant did not compile.
        from ._composer import factory_errors

        factory_errs = factory_errors(cfg)
        if factory_errs:
            _refuse(factory_errs)
        # gh-2856: a `check_fn` that is not a name, or not on the source.
        from ._composer import check_fn_errors

        check_fn_errs = check_fn_errors(cfg)
        if check_fn_errs:
            _refuse(check_fn_errs)
        # gh-3119: the same for `fs_check_fn`, which also needs a segment fs.
        from ._composer import fs_check_fn_errors

        fs_check_errs = fs_check_fn_errors(cfg)
        if fs_check_errs:
            _refuse(fs_check_errs)
    # gh-2112: a name twice in one C struct or parameter list. After the
    # group expansion (gh-2799), so two `init_groups` rows making one name
    # are refused here as `save` refuses them, not only by a later write.
    dupes = duplicate_name_errors(cfg) + shared_record_errors(cfg)
    if dupes:
        _refuse(dupes)
    # gh-2948: two [[enum]] rows one extension would publish as one
    # attribute.
    from ._enumc import attribute_errors

    same_attribute = attribute_errors(cfg)
    if same_attribute:
        _refuse(same_attribute)
    # gh-2926: a name jm would derive a C name in `Py` / `_Py` from, which
    # is `Python.h`'s; here, so the compiler is not what reports it.
    from ._csym import reserved_errors

    reserved = reserved_errors(cfg)
    if reserved:
        _refuse(reserved)
    # gh-1722: a `why` key is a switch, and a function NAME is the natural
    # wrong guess -- accepted as truthy, it rendered a two-argument call to
    # a one-argument reader and failed at C compile, far from this line.
    # After the group expansion (gh-2552), so an init param a group names
    # `why` meets the same refusal as one written out.
    why_errors = _why_key_errors(cfg)
    if why_errors:
        _refuse(why_errors)
    # gh-1756: a `str_hint` that would be accepted and never shown. After the
    # group expansion, so the init params it makes are checked too.
    from ._coerce import str_hint_errors

    hint_errors = str_hint_errors(cfg)
    if hint_errors:
        _refuse(hint_errors)
    # gh-2004: likewise a `rank` / `elements_per_sample` no acquisition would
    # read, on the same rows and after the same expansion.
    from ._coerce import shape_key_errors

    shape_errors = shape_key_errors(cfg)
    if shape_errors:
        _refuse(shape_errors)
    # gh-2327: a `retain` that would keep nothing alive -- on a param that
    # is not a capsule, or a method whose binding has no one success point.
    from ._retain import errors as retain_errors

    retain_errs = retain_errors(cfg)
    if retain_errs:
        _refuse(retain_errs)
    # gh-2360: a method-param `required` on a param that is not a capsule,
    # or not a bool.
    from ._context._parse import init_param_optional_errors, required_errors

    required_errs = required_errors(cfg)
    if required_errs:
        _refuse(required_errs)
    # gh-2697: an init-param `optional` on anything but an array, which the
    # module `.pyi` read as `T | None = None` and no binding honoured.
    optional_errs = init_param_optional_errors(cfg)
    if optional_errs:
        _refuse(optional_errs)
    # gh-2204: a `consumed_fn` no binding would call -- on a method that is
    # not a list of records, or has no input block to re-offer.
    consumed_errors = _consumed_fn_errors(cfg)
    if consumed_errors:
        _refuse(consumed_errors)
    # gh-3172: a `stream()` key with a value nothing could generate.
    stream_errs = _stream_key_errors(cfg)
    if stream_errs:
        _refuse(stream_errs)
    # gh-3174: a `module_init_fn` C could not call.
    init_errors = _module_init_fn_errors(cfg)
    if init_errors:
        _refuse(init_errors)
    # gh-2680: a `max_out_fn` no binding would call, or could not.
    max_out_errors = _max_out_fn_errors(cfg)
    if max_out_errors:
        _refuse(max_out_errors)
    # gh-3081: an output whose length would be the first of several
    # arrays', a guess the C is never told about.
    guess_errors = first_array_guess_errors(cfg)
    if guess_errors:
        _refuse(guess_errors)
    # gh-2683: a scalar `out` param that would be bound as an input, or
    # returned where the result has no room for it.
    out_errors = scalar_out_errors(cfg)
    if out_errors:
        _refuse(out_errors)
    # gh-2755: a module function's single record -- `single` with no
    # columns, a record key with no `single`, or a key it never reads.
    record_errors = function_record_errors(cfg)
    if record_errors:
        _refuse(record_errors)
    # gh-2470: a set_state status table with no set_state, or a row the
    # shared validator refuses on every other table face.
    set_state_errors = _set_state_status_errors_errors(cfg)
    if set_state_errors:
        _refuse(set_state_errors)
    from ._keys import (
        default_raw_errors,
        project_own_key_errors,
        warn_unknown_keys,
    )

    # gh-1752, gh-3168: a project-declared key jm itself reads is a mistake,
    # and the walk below would take the declaration at its word.
    own_key_errors = project_own_key_errors(cfg)
    if own_key_errors:
        _refuse(own_key_errors)
    # gh-2709: an init-param's `default_raw` on a parameter that does not
    # read it. Warned about, it exited 0 and the argument rendered required.
    raw_errors = default_raw_errors(cfg)
    if raw_errors:
        _refuse(raw_errors)
    warn_unknown_keys(cfg)
    # gh-1368: a retired switch still loads; it just says it does nothing.
    warn_retired_platforms(cfg)
    # gh-2983: a test-only link library with no C test to reach.
    warn_unread_test_libs(cfg)
    # gh-1202: a hand-written `*_extra.c` that nothing includes. Reported from
    # here for the same reason the key walk is -- `load` is the one place every
    # command passes through, and the file is invisible to every check that
    # reads only the manifest, which is what let it compile into nothing in
    # silence.
    from ._extrahook import warn_unwired_hooks

    warn_unwired_hooks(root, cfg=cfg)
    return cfg


#: Marks a component `_expand_templates` created. Private, and never written
#: back: the manifest keeps the DECLARATION -- one ``[template.X]`` and its
#: ``instances`` rows -- and `save` folds every instance away again.
TEMPLATE_ORIGIN_KEY = "_template"

#: ``{name}`` in a template VALUE. Keys and table names never interpolate
#: (gh-1310): the manifest has to parse, and read, without expanding it.
_SLOT_RE = _re.compile(r"\{([A-Za-z_]\w*)\}")

#: Keys a ``[template.X]`` table owns; everything else is the component body.
_TEMPLATE_OWN_KEYS = ("params", "instances", "module")


def templates(cfg: dict) -> "dict[str, dict]":
    """The ``[template.X]`` tables, by name."""
    t = cfg.get("template") or {}
    return {k: v for k, v in t.items() if isinstance(v, dict)}


def _fill_slots(value, row: dict, where: str, errors: "list[str]"):
    """*value* with every ``{param}`` replaced from *row*, recursively.

    Only string values are touched -- never a key -- and a slot naming
    nothing in *row* is an error rather than left in place, because a typo
    in a slot name would otherwise ship ``{elme}`` into C.
    """
    if isinstance(value, str):

        def one(m):
            name = m.group(1)
            if name not in row:
                errors.append(
                    f"{where}: `{{{name}}}` is not one of its params"
                )
                return m.group(0)
            return str(row[name])

        return _SLOT_RE.sub(one, value)
    if isinstance(value, dict):
        return {
            k: _fill_slots(v, row, f"{where}.{k}", errors)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_fill_slots(v, row, where, errors) for v in value]
    return value


def expand_template(name: str, spec: dict) -> "tuple[dict, list[str]]":
    """``({instance_id: component}, errors)`` for ``[template.<name>]``.

    gh-1310. One declaration, N components -- and the property that earns the
    feature is that a sibling CANNOT diverge: ``params`` is a closed list and
    an instance row may set exactly those keys (plus ``id``) and nothing
    else, so there is no syntax in which one instance disagrees about
    ``mutable`` or gains a property its siblings lack. A genuine one-off
    difference means declaring that component outside the template.

    Examples
    --------
    >>> comps, errs = expand_template("f32_to_int", {
    ...     "params": ["elem", "Elem"],
    ...     "arg_type": "float", "return_type": "{elem}",
    ...     "class_name": "F32To{Elem}",
    ...     "instances": [{"id": "f32_to_i16", "elem": "int16_t", "Elem": "I16"}],
    ... })
    >>> errs, comps["f32_to_i16"]["return_type"], comps["f32_to_i16"]["class_name"]
    ([], 'int16_t', 'F32ToI16')
    >>> expand_template("t", {"params": ["a"], "instances": [
    ...     {"id": "x", "a": "1", "mutable": "true"}]})[1]  # doctest: +ELLIPSIS
    ['[template.t] instance `x` sets `mutable`: instances may set only ...']
    """
    errors: list[str] = []
    params = list(spec.get("params") or [])
    body = {k: v for k, v in spec.items() if k not in _TEMPLATE_OWN_KEYS}
    out: dict = {}
    for row in spec.get("instances") or []:
        iid = row.get("id")
        if not iid:
            errors.append(f"[template.{name}] an instance has no `id`")
            continue
        for k in row:
            if k != "id" and k not in params:
                errors.append(
                    f"[template.{name}] instance `{iid}` sets `{k}`: instances"
                    f" may set only `params` ({', '.join(params) or 'none'})."
                    " A one-off difference means declaring this component"
                    " outside the template."
                )
        for p in params:
            if p not in row:
                errors.append(
                    f"[template.{name}] instance `{iid}` does not set `{p}`"
                )
        vals = {"id": iid, **{p: row[p] for p in params if p in row}}
        comp = _fill_slots(
            _copy.deepcopy(body), vals, f"[template.{name}]", errors
        )
        comp[TEMPLATE_ORIGIN_KEY] = name
        out[iid] = comp
    return out, errors


def _why_key_errors(cfg: dict) -> "list[str]":
    """Every ``why`` switch given something other than ``true``/``false``.

    ``[module.X.json] from_json_why`` / ``from_file_why``, a module
    function's ``why``, an owned-pointer source field's ``parse_why``
    (gh-1735) and a composer's ``create_why`` (gh-1755) each say that an EXISTING function takes a trailing
    ``const char **why`` (gh-1706). None of them names a function, but a name
    is what an author reaches for, and a string is truthy: jm accepted it and
    rendered ``<fn>(json, &_why)`` against a one-argument reader, which failed
    in the C compiler (gh-1722). Refused here, where the line can be named.

    Examples
    --------
    >>> bad = {"module": {"m": {"json": {"from_json_why": "f"}}}}
    >>> _why_key_errors(bad)[0].split(":")[0]
    "[module.m.json] from_json_why = 'f' must be true or false"
    >>> _why_key_errors({"module": {"m": {"functions": [{"name": "g", "why": True}]}}})
    []

    An object's or a view's ``create_why`` (gh-2552) is the same switch, for
    its constructor, and is refused, as ``why`` without ``check_return`` is
    (gh-1706), where nothing would raise the sentence: with no
    ``create_error`` in force -- the view's own or the one it inherits --
    a NULL create() keeps jm's undeclared ``MemoryError``.

    >>> _why_key_errors({"g": {"create_why": True}})[0].split(":")[0]
    '[g] create_why = true needs a create_error'
    """
    errors: list[str] = []
    for comp in components(cfg):
        entry = cfg.get(comp)
        if not isinstance(entry, dict):
            continue
        # The params each constructor really takes: a view with none of its
        # own takes its parent's (`view_init_params`), so asking the view's
        # table alone missed a parent param named `why`.
        rows = [
            (
                f"[{comp}]",
                entry,
                create_error(cfg, comp),
                lambda c=comp: [p[0] for p in init_params(cfg, c)],
            )
        ]
        rows += [
            (
                f"[[{comp}.views]] {v.get('class_name', '?')!r}",
                v,
                view_create_error(cfg, comp, v),
                lambda c=comp, v=v: [
                    p[0] for p in view_init_params(cfg, c, v)
                ],
            )
            for v in views(cfg, comp)
            if isinstance(v, dict)
        ]
        for where, table, category, params in rows:
            errors += _create_why_errors(where, table, category, params)
        errors += _method_why_errors(cfg, comp)
        errors += _filename_errors(cfg, comp)  # gh-3208
    for mid, mod in (cfg.get("module") or {}).items():
        if not isinstance(mod, dict):
            continue
        # gh-2407: a handle method's `why`, in the handle's vocabulary.
        if is_handle_module(cfg, mid):
            from ._context._diagnostics import (
                method_status_out_errors,
                method_why_errors,
            )

            for m in handle_methods(cfg, mid):
                for check in (method_status_out_errors, method_why_errors):
                    errors += check(
                        f"[[module.{mid}.methods]] {m.get('name', '?')!r}",
                        m,
                        [str(a.get("name", "")) for a in m.get("args") or []],
                        handle=True,
                    )
        jtbl = mod.get("json")
        for face in ("from_json", "from_file"):
            key = f"{face}_why"
            if isinstance(jtbl, dict) and key in jtbl:
                v = jtbl[key]
                if not isinstance(v, bool):
                    errors.append(
                        f"[module.{mid}.json] {key} = {v!r} must be true or "
                        f"false: it marks {face}_fn as taking a trailing "
                        f"`const char **why`. Name the function in {face}_fn."
                    )
        # gh-1755: a composer's `create_why` is the same switch, for its
        # create (`create_fn`, or the `<backing>_create` default).
        if "create_why" in mod and not isinstance(mod["create_why"], bool):
            errors.append(
                f"[module.{mid}] create_why = {mod['create_why']!r} must be "
                "true or false: it marks the composer's create as taking a "
                "trailing `const char **why`. Name the function in "
                "create_fn."
            )
        # gh-1735: an owned-pointer source field's `parse_why` is the same
        # switch, for its `parse_fn`.
        src = mod.get("source")
        rows = (src.get("fields") or []) if isinstance(src, dict) else []
        for f in rows:
            if isinstance(f, dict) and "parse_why" in f:
                v = f["parse_why"]
                if not isinstance(v, bool):
                    errors.append(
                        f"[[module.{mid}.source.fields]] "
                        f"{f.get('name', '?')}: parse_why = {v!r} must be "
                        "true or false: it marks parse_fn as taking a "
                        "trailing `const char **why`. Name the function in "
                        "parse_fn."
                    )
        for fn in mod.get("functions") or []:
            if isinstance(fn, dict) and "why" in fn:
                v = fn["why"]
                if not isinstance(v, bool):
                    errors.append(
                        f"[[module.{mid}.functions]] {fn.get('name', '?')}: "
                        f"why = {v!r} must be true or false: it marks the "
                        "function as taking a trailing `const char **why`."
                    )
    return errors


def _method_why_errors(cfg: dict, comp: str) -> "list[str]":
    """`method_why_errors` over *comp*'s methods and its views' (gh-2574),
    and `method_status_out_errors` (gh-2584).

    A view's are the entries it renders (`resolved_view_methods`): an
    override of a parent method carries the parent's params, so a parent
    param named ``why`` meets the view's ``why`` the way it meets the
    parent's.

    Examples
    --------
    >>> cfg = {"o": {"methods": [{"name": "m", "why": True}]}}
    >>> _method_why_errors(cfg, "o")[0][:40]
    "[[o.methods]] 'm' declares why = true, b"
    """
    from ._context._diagnostics import (
        method_errno_errors,
        method_short_count_errors,
        method_status_out_errors,
        method_why_errors,
    )

    def names(m: dict) -> "list[str]":
        rows = m.get("params") or []
        return [str(p.get("name", "")) for p in rows if isinstance(p, dict)]

    tables = [(f"[[{comp}.methods]]", methods(cfg, comp))]
    tables += [
        (
            f"[[{comp}.views]] {v.get('class_name', '?')!r} method",
            resolved_view_methods(cfg, comp, v),
        )
        for v in views(cfg, comp)
        if isinstance(v, dict)
    ]
    errors: list[str] = []
    for where, rows in tables:
        for m in rows:
            if isinstance(m, dict):
                # gh-2584: `status_out`'s refusals, on the same rows, and
                # `short_count`'s (gh-3207), and `error_errno`'s (gh-3208).
                for check in (
                    method_errno_errors,
                    method_short_count_errors,
                    method_status_out_errors,
                    method_why_errors,
                ):
                    errors += check(
                        f"{where} {m.get('name', '?')!r}", m, names(m)
                    )
    return errors


def _create_why_errors(
    where: str,
    table: dict,
    category: str,
    params: "Callable[[], list[str]]" = lambda: [],
) -> "list[str]":
    """Why *table*'s ``create_why`` cannot be generated, or ``[]`` (gh-2552).

    *where* names the table in the message, *category* is the
    ``create_error`` in force for it, and *params* gives the names of the
    init params the constructor takes -- a view's inherited ones included
    -- called only when they are asked about. Three refusals, each the
    gh-1706 one for a module function's ``why``: a value that is not a
    bool (gh-1722), no exception to raise the sentence as, and an init
    param named ``why`` -- jm appends that parameter itself.

    Examples
    --------
    >>> _create_why_errors("[g]", {"create_why": "f"}, "ValueError")[0][:30]
    "[g] create_why = 'f' must be t"
    >>> _create_why_errors("[g]", {"create_why": True}, "ValueError")
    []
    >>> _create_why_errors(
    ...     "[g]", {"create_why": True}, "ValueError", lambda: ["why"]
    ... )[0][:31]
    '[g] declares create_why = true '
    >>> _create_why_errors("[g]", {}, "")
    []
    """
    if "create_why" not in table:
        return []
    value = table["create_why"]
    if not isinstance(value, bool):
        return [
            f"{where} create_why = {value!r} must be true or false: it "
            "says whether the constructor takes a trailing "
            "`const char **why`. Write `create_why = true`, or drop the key."
        ]
    if not value:
        return []
    if not category:
        return [
            f"{where} create_why = true needs a create_error: the sentence "
            "the constructor writes to `const char **why` is raised as the "
            "declared create_error, and with none a refused create() "
            "reports MemoryError. Declare one (`jm error`), or drop "
            "create_why."
        ]
    if "why" in params():
        return [
            f"{where} declares create_why = true and an init param named "
            "`why`; jm appends `const char **why` itself. Rename the "
            "parameter."
        ]
    return []


def _consumed_fn_errors(cfg: dict) -> "list[str]":
    """Every method ``consumed_fn`` no binding would call (gh-2204).

    Each row is asked `_record.consumed_fn_why_not`, the predicate ``jm
    method`` asks before it writes, over an object's methods and its views'
    -- the two tables whose methods `make_methods_ctx` renders.

    Examples
    --------
    >>> bad = {"det": {"methods": [{"name": "scan", "consumed_fn": "f"}]}}
    >>> _consumed_fn_errors(bad)[0].split(":")[0]
    "[[det.methods]] 'scan'"
    >>> _consumed_fn_errors({"det": {"methods": [{"name": "scan"}]}})
    []
    """
    from . import _record

    errors: list[str] = []
    for comp in components(cfg):
        # gh-2974: `components` yields tables only, so no guard here.
        rows = [(f"[[{comp}.methods]]", m) for m in methods(cfg, comp)]
        rows += [
            (f"[[{comp}.views]] {v.get('class_name', '?')!r} method", m)
            for v in views(cfg, comp)
            if isinstance(v, dict)
            for m in view_methods(v)
        ]
        for where, m in rows:
            if not isinstance(m, dict):
                continue
            why = _record.consumed_fn_why_not(
                m, f"{where} {m.get('name', '?')!r}"
            )
            if why:
                errors.append(why)
    return errors


def scalar_out_errors(cfg: dict) -> "list[str]":
    """Every scalar ``out`` param jm would not bind as an output (gh-2683).

    A scalar param with ``out = true`` (or ``mutable``) was bound as an
    INPUT on every face -- the prototype by value, the caller passing it --
    so the value the C function was declared to hand back never came back.

    - On a module function it is an output now; the shapes that have no
      room for one are `_render.scalar_out_why_not`'s, the predicate ``jm
      function`` and the renderer ask too.
    - On a method (an object's or a view's) it is refused: only a function
      supports it, and gh-2685 tracks the method faces.

    Examples
    --------
    >>> bad = {"o": {"methods": [{"name": "peek",
    ...     "params": [{"name": "n", "type": "int", "out": True}]}]}}
    >>> scalar_out_errors(bad)[0].split(":")[0]
    "[[o.methods]] 'peek' param 'n'"
    >>> m = {"o": {"methods": [{"name": "peek",
    ...     "params": [{"name": "n", "type": "int", "mutable": True}]}]}}
    >>> "mutable = true on a scalar" in scalar_out_errors(m)[0]
    True
    >>> scalar_out_errors({"o": {"methods": [{"name": "peek"}]}})
    []
    """
    from ._render import scalar_out_why_not
    from ._types import param_scalar_out

    errors: list[str] = []
    for mid in modules(cfg):
        for fn in module_functions(cfg, mid):
            if isinstance(fn, dict):
                why = scalar_out_why_not(fn)
                if why:
                    errors.append(f"[[module.{mid}.functions]] {why}")
    for table, m in declared_methods(cfg):
        for p in m.get("params") or []:
            if isinstance(p, dict) and param_scalar_out(p):
                # The key the row spells: `mutable` asks the same question.
                key = "out" if _truthy(p.get("out")) else "mutable"
                errors.append(
                    f"[[{table}]] {m.get('name', '?')!r} param "
                    f"{p.get('name', '?')!r}: {key} = true on a scalar is "
                    "supported on a module function only, where the value "
                    "comes back as the result; a method has no such binding "
                    f"yet (gh-2685). Return it from the method, or drop "
                    f"{key} = true."
                )
    return errors


def function_record_errors(cfg: dict) -> "list[str]":
    """Every module function whose single-record declaration is refused.

    gh-2755. A ``[[module.X.functions]]`` row with ``single = true``
    returns ONE named record, the struct its C function returns by value.
    The rules are `_record.function_single_why_not`'s, which ``jm
    function`` asks too, so the command and ``apply`` refuse one row.

    Examples
    --------
    >>> bad = {"module": {"m": {"functions": [
    ...     {"name": "f", "return_type": "rec_t", "single": True}]}}}
    >>> function_record_errors(bad)[0].split(":")[0]
    "[[module.m.functions]] function 'f'"
    >>> function_record_errors({"module": {"m": {"functions": [
    ...     {"name": "f"}]}}})
    []
    """
    from . import _record

    errors: list[str] = []
    for mid in modules(cfg):
        for fn in module_functions(cfg, mid):
            if isinstance(fn, dict):
                why = _record.function_single_why_not(
                    fn, record_scope(cfg, "")
                )
                if why:
                    errors.append(f"[[module.{mid}.functions]] {why}")
        # gh-1268's refusal, for the whole extension module: two records
        # under one public name with different fields. `_record.resolve`
        # raises it while the C is assembled, which was a traceback.
        conflict = _record.name_conflict(module_record_regs(cfg, mid, ""))
        if conflict:
            errors.append(f"[module.{mid}] {conflict}")
    return errors + record_import_errors(cfg)


def module_record_regs(
    cfg: dict, module: "str | None", object_name: str
) -> list:
    """Every record already published by the extension module in play.

    gh-1268. The unit is the **extension module**: a module's objects, their
    views and its functions (gh-2755) all land in one `.so` and share one
    attribute namespace, while a standalone object's `.so` holds only its
    own. ``jm method``, ``jm function`` and the load ask it, so each refuses
    a record name the module already publishes with other fields, before
    `_record.resolve` would raise while the C is assembled.

    The views are the ones the module's ``.so`` registers, in the order the
    aggregator registers them (`module_views`, gh-2516): its own objects'
    views placed here, then other modules' views placed here. A view placed
    in ANOTHER module shares nothing with this one, so it is not listed.

    A home view that merely inherits a parent's record method is not
    listed -- ``view_methods`` carries only what the view declares itself
    -- and it does not need to be: an inherited method is the parent's
    dict, so it contributes the name and shape the parent already does. A
    foreign view's parent is not in this module, so its inherited methods
    are listed, from the overlay the stub and the fragment render
    (`_stubs.view_overlay`).
    """
    from . import _record

    out: list = []
    if not module:
        prefix = resolved_class_name(cfg, object_name)
        out += _record.registrations(
            resolved_methods(cfg, object_name), prefix
        )
        for view in views(cfg, object_name):
            out += _record.registrations(
                resolved_methods(cfg, object_name, view_methods(view)),
                view.get("class_name") or prefix,
            )
        return out
    own = module_objects(cfg, module)
    for obj in own:
        out += _record.registrations(
            resolved_methods(cfg, obj), resolved_class_name(cfg, obj)
        )
    for parent, view in module_views(cfg, module):
        prefix = view.get("class_name") or resolved_class_name(cfg, parent)
        if parent in own:
            rows = view_methods(view)
        else:
            from ._stubs import view_overlay

            synth, vcfg = view_overlay(cfg, parent, view)
            rows = methods(vcfg, synth)
        out += _record.registrations(
            resolved_methods(cfg, parent, rows), prefix
        )
    out += _record.function_registrations(resolved_functions(cfg, module))
    return out


class _RecordUnit(NamedTuple):
    """One extension module and the records it publishes (gh-3157)."""

    label: str  # how the manifest spells it: ``[module.x]`` or ``[obj]``
    package: str  # the path its classes are imported from
    extension: str  # the C extension that creates them
    regs: list  # `module_record_regs`


def _record_unit(
    cfg: dict, module: str, object_name: str
) -> "_RecordUnit | None":
    """The unit *module*, or the standalone *object_name*, is built into.

    ``None`` when it publishes no record, which is most of them: it takes
    none from another module and gives none.

    >>> row = {"name": "f", "single": True, "return_type": "r_t",
    ...        "result_fields": [{"name": "x", "type": "int"}]}
    >>> cfg = {"project": {"name": "p"}, "o": {"methods": [row]},
    ...        "module": {"m": {"functions": [row]}, "n": {}}}
    >>> _record_unit(cfg, "m", "")[:3]
    ('[module.m]', 'p.m', 'p.m.m')
    >>> _record_unit(cfg, "", "o")[:3]
    ('[o]', 'p.o', 'p.o')
    >>> _record_unit(cfg, "n", "") is None
    True
    """
    from ._docstring import class_import_path

    regs = module_record_regs(cfg, module, object_name)
    if not regs:
        return None
    pkg = project_name(cfg).replace("-", "_")
    if not module:
        path = f"{pkg}.{object_name}"
        return _RecordUnit(f"[{object_name}]", path, path, regs)
    path = class_import_path(pkg, module_package_resolved(cfg, module))
    leaf = module_paths(module).leaf
    return _RecordUnit(f"[module.{module}]", path, f"{path}.{leaf}", regs)


def _record_units(cfg: dict) -> "list[_RecordUnit]":
    """Every unit of the project that publishes a record, modules first."""
    units = [_record_unit(cfg, m, "") for m in modules(cfg)]
    units += [
        _record_unit(cfg, "", c)
        for c in components(cfg)
        if not module_of(cfg, c)
    ]
    return [u for u in units if u]


def _record_sources(
    unit: _RecordUnit, units: "list[_RecordUnit]"
) -> "dict[str, tuple]":
    """``name -> (unit, reg)`` for each record *unit* takes from another.

    A record is another unit's when one of *unit*'s rows names that unit's
    import path as its ``record_module`` and a row THERE defines a record of
    the name: with no ``record_module``, or with that unit's own. One such
    row decides for the whole unit, since a ``.so`` holds one type per name
    (`_record.resolve`).
    """
    out: dict[str, tuple] = {}
    for reg in unit.regs:
        if not reg.module or reg.module == unit.package or reg.name in out:
            continue
        for other in units:
            if other.package != reg.module:
                continue
            for theirs in other.regs:
                if theirs.name == reg.name and theirs.module in (
                    "",
                    other.package,
                ):
                    out.setdefault(reg.name, (other, theirs))
    return out


def record_imports(cfg: dict, module: str, object_name: str = "") -> dict:
    """``record name -> RecordImport`` for each record this binding imports.

    gh-3157. ``record_module`` used to set only the name a record type
    reports, so two modules returning one C struct each built a class
    claiming to be ``p.ber.Rate``, and ``isinstance`` across them was false.
    Naming another module OF THE SAME PROJECT that defines the record now
    means that module's class. A ``record_module`` that names anything else
    -- this module, the project's root, a package jm does not build -- sets
    the name alone, as before.

    *module* is the module id, or ``""`` with the standalone *object_name*.

    >>> row = {"name": "f", "single": True, "record_name": "Rate",
    ...        "record_module": "p.ber",
    ...        "result_fields": [{"name": "x", "type": "double"}]}
    >>> cfg = {"project": {"name": "p"},
    ...        "module": {"ber": {"functions": [row]},
    ...                   "wfm": {"functions": [row]}}}
    >>> record_imports(cfg, "wfm")["Rate"].extension
    'p.ber.ber'
    >>> record_imports(cfg, "ber")
    {}
    """
    from ._record import RecordImport

    if not module and object_name not in cfg:
        return {}
    unit = _record_unit(cfg, module, object_name)
    if not unit or all(r.module in ("", unit.package) for r in unit.regs):
        return {}
    return {
        name: RecordImport(src.package, src.extension)
        for name, (src, _reg) in _record_sources(
            unit, _record_units(cfg)
        ).items()
    }


def record_import_errors(cfg: dict) -> "list[str]":
    """Every shared record the project cannot build (gh-3157).

    Two refusals. The fields differ from the defining module's: the binding
    would fill one struct's columns into a type made for another. And two
    modules that take records from each other: each imports the other while
    it is itself being imported, so neither can finish.
    """
    units = _record_units(cfg)
    if all(r.module in ("", u.package) for u in units for r in u.regs):
        return []

    def shape(reg) -> str:
        return ", ".join(f"{n}:{t}" for n, t in reg.shape) or "(no fields)"

    errors: list[str] = []
    needs: dict[str, set[str]] = {}
    for unit in units:
        sources = _record_sources(unit, units)
        needs[unit.label] = {src.label for src, _ in sources.values()}
        for reg in unit.regs:
            if reg.name not in sources:
                continue
            src, theirs = sources[reg.name]
            if reg.shape != theirs.shape:
                errors.append(
                    f"{unit.label} record '{reg.name}' is {src.package}'s "
                    f"(record_module), but the fields differ:\n"
                    f"  {src.label} {theirs.sid}: {shape(theirs)}\n"
                    f"  {unit.label} {reg.sid}: {shape(reg)}\n"
                    f"Make the result_fields agree, or give one record its "
                    f"own record_name."
                )
    for label in needs:
        path = _import_cycle(label, needs)
        # Once per cycle, from its first member by name.
        if path and label == min(path):
            errors.append(
                f"{label} modules take records from each other "
                f"({' -> '.join([*path, label])}), so none of them can be "
                f"imported first. Define those records in one module and "
                f"name it as record_module in the others."
            )
    return errors


def _import_cycle(start: str, needs: "dict[str, set[str]]") -> "list[str]":
    """The path from *start* back to itself in *needs*, or ``[]``.

    >>> _import_cycle("a", {"a": {"b"}, "b": {"a"}})
    ['a', 'b']
    >>> _import_cycle("a", {"a": {"b"}, "b": set()})
    []
    """
    stack = [[start]]
    seen: set[str] = set()
    while stack:
        path = stack.pop()
        for nxt in sorted(needs.get(path[-1], ())):
            if nxt == start:
                return path
            if nxt not in seen:
                seen.add(nxt)
                stack.append([*path, nxt])
    return []


def _refuse(errors: "list[str]") -> None:
    """Refuse with every manifest error at once; a template that cannot
    expand, or a family that cannot be included, has no meaning to fall
    back to.

    Raises a :class:`Refusal` carrying each error, duplicates dropped
    (gh-2440). It printed them and raised ``SystemExit(1)``, which is right
    for a command and wrong for a library call (`just_makeit.load_manifest`):
    a script got its stderr written to and an exit to catch. The CLI
    boundary prints the refusal as the same ``error:`` lines, exit 1.
    """
    raise Refusal.of(errors)


def _expand_templates(cfg: dict) -> None:
    """Turn each ``[template.X]`` into its instances, in place (gh-1310).

    Here, in `load`, for the reason `_expand_init_groups` gives: every reader
    passes through `load`, so every downstream face -- `_object`, the stubs,
    `status`, `apply` -- sees N ordinary components and needs no change. It is
    recomputed on every read, so there is no materialised copy to go stale.
    ``module = "<m>"`` on the template appends the instance ids to that
    module's ``objects``, so they are listed once, in the instance rows.
    """
    errors: list[str] = []
    for name, spec in templates(cfg).items():
        comps, errs = expand_template(name, spec)
        errors += errs
        mod = spec.get("module")
        if mod and mod not in (cfg.get("module") or {}):
            errors.append(f"[template.{name}] module `{mod}` is not declared")
        for iid, comp in comps.items():
            if iid in cfg or iid in RESERVED_SECTIONS:
                errors.append(
                    f"[template.{name}] instance `{iid}` is also declared as a"
                    " component; declare it once, in one place"
                )
                continue
            cfg[iid] = comp
            if mod and mod in (cfg.get("module") or {}):
                objs = cfg["module"][mod].setdefault("objects", [])
                if iid not in objs:
                    objs.append(iid)
    if errors:
        _refuse(errors)


def _names_its_keys(path: tuple) -> bool:
    """Whether every key of the table at *path* is a NAME the author chose.

    The top level names components, ``[module]`` names modules, and a
    module's ``reexports`` table names the submodules it re-exports from
    (gh-2608: doppler's ``_cic_design``). Any of these may start with ``_``.
    Everywhere else a ``_`` key is runtime state (:func:`is_runtime_key`).

    >>> _names_its_keys(()), _names_its_keys(("module", "m", "reexports"))
    (True, True)
    >>> _names_its_keys(("fir",))
    False
    """
    return (
        path in ((), ("module",))
        or len(path) == 3
        and path[0] == "module"
        and path[2] == "reexports"
    )


def is_runtime_key(path: tuple, key: object) -> bool:
    """Whether *key*, in the table at *path*, is runtime state, not manifest.

    A key beginning ``_`` inside a table is state that `load` or a command
    attaches (``_doc_blocks``, ``_group``, ``_template``,
    ``_version_deferred``) and no writer persists. A key that is a NAME
    (:func:`_names_its_keys`) is the author's whatever it starts with.

    The one answer every reader and writer of the manifest asks --
    :func:`_strip_private`, :func:`_declared` (so :func:`_dump`) and the
    layout-preserving :func:`_sync` -- so they cannot disagree about a key:
    `_sync` once dropped a ``_cic_design`` reexport that `_dump` kept
    (gh-2608).

    >>> is_runtime_key(("fir",), "_doc_blocks")
    True
    >>> is_runtime_key(("module", "wfm", "reexports"), "_cic_design")
    False
    >>> is_runtime_key((), "_x")
    False
    """
    return str(key).startswith("_") and not _names_its_keys(path)


def _strip_private(value, path: tuple = ()):
    """*value*, the table at *path*, without its runtime keys
    (:func:`is_runtime_key`), recursively: runtime state that `load` or a
    command attaches (``_doc_blocks``, ``_group``) is not part of what the
    manifest declares."""
    if isinstance(value, dict):
        return {
            k: _strip_private(v, path + (k,))
            for k, v in value.items()
            if not is_runtime_key(path, k)
        }
    if isinstance(value, list):
        return [_strip_private(v, path) for v in value]
    return value


def _without_template_expansion(cfg: dict) -> dict:
    """*cfg* with every template instance folded back into its template.

    The symmetric half of `_expand_templates`: what `load` unfolds, `save`
    folds back, so no command can write the N components out.

    And it refuses, rather than drops, an instance that no longer matches
    its template. A verb run on an instance -- ``jm method f32_to_i16 ...``
    -- edits the expanded component; folding it back would silently discard
    the edit. The change belongs on the template, or the component belongs
    outside it, and only the author can say which.
    """
    if not templates(cfg):
        return cfg
    cfg = _copy.deepcopy(cfg)
    errors: list[str] = []
    for name, spec in templates(cfg).items():
        fresh, _ = expand_template(name, spec)
        mod = spec.get("module")
        for iid, comp in fresh.items():
            cur = cfg.get(iid)
            if cur is None or cur.get(TEMPLATE_ORIGIN_KEY) != name:
                continue
            if _strip_private(cur, (iid,)) != _strip_private(comp, (iid,)):
                errors.append(
                    f"`{iid}` is an instance of [template.{name}], and this"
                    " command changed it. Make the change on the template, or"
                    " declare the component outside it."
                )
                continue
            del cfg[iid]
            if mod:
                objs = (cfg.get("module") or {}).get(mod, {}).get("objects")
                if isinstance(objs, list) and iid in objs:
                    objs.remove(iid)
    if errors:
        _refuse(errors)
    return cfg


#: Marks an `init_param` that `_expand_init_groups` created. Private, and never
#: written back: the manifest keeps the DECLARATION (`[[group]]` plus one
#: `[[<obj>.init_groups]]` row) and the writer skips anything carrying this, so
#: a round-trip through `jm apply` cannot silently flatten the group into the
#: 34 hand-written params it exists to remove.
GROUP_ORIGIN_KEY = "_group"


def groups(cfg: dict) -> dict[str, list[dict]]:
    """The `[[group]]` registry: name → its ordered field dicts.

    A group is a *declaration of a repeat*, not a type. jm's type vocabulary
    still has no struct in either direction, and this deliberately does not
    add one — see gh-999, which asks for the ergonomics without touching the
    type system.
    """
    out: dict[str, list[dict]] = {}
    for g in cfg.get("group", []) or []:
        name = g.get("name")
        if name:
            out[name] = [dict(f) for f in g.get("fields", []) or []]
    return out


def _expand_init_groups(cfg: dict) -> None:
    """Turn each `[[<obj>.init_groups]]` row into prefixed `init_params`.

    Mutates *cfg* in place, appending to the object's own `init_params` so a
    hand-written param and a grouped one can coexist and keep their declared
    order relative to each other: groups instantiate after the explicit list,
    which is the order the manifest reads in.

    The expansion is deliberately *exactly* what writing the params out by
    hand produces. Every downstream face — the C prototype, the kwlist, the
    `.pyi`, the docstring — sees ordinary `init_params` and needs no change,
    which is what makes this a declaration feature rather than a type-system
    one.

    A row naming a group that does not exist expands to nothing here, and
    `load` then refuses it through :func:`reference_errors` (gh-1914). It
    was once left alone on the belief that `_keys` reported it; `_keys`
    checks key names, never the value, so the row was dropped in silence.
    """
    registry = groups(cfg)
    if not registry:
        return
    for comp, data in cfg.items():
        if not isinstance(data, dict):
            continue
        rows = data.get("init_groups")
        if not rows:
            continue
        expanded: list[dict] = []
        for row in rows:
            name = row.get("group")
            # A value that is no string names no group: `reference_errors`
            # refuses it, rather than a lookup raising `TypeError` here.
            fields = registry.get(name) if isinstance(name, str) else None
            if fields is None:
                continue
            prefix = row.get("prefix", "")
            for f in fields:
                p = dict(f)
                p["name"] = f"{prefix}_{f['name']}" if prefix else f["name"]
                p[GROUP_ORIGIN_KEY] = row.get("group", "")
                expanded.append(p)
        if expanded:
            data["init_params"] = list(data.get("init_params", [])) + expanded


def reference_errors(cfg: dict) -> "list[str]":
    """Every reference by name to a declaration the manifest does not have.

    gh-1914. A ``[[<obj>.init_groups]]`` row naming no ``[[group]]`` was
    skipped by the expansion, so the constructor simply lacked the params
    and ``status``, ``config`` and ``apply`` all exited 0. The same held for
    every reference below: what named nothing was dropped, or rendered as
    an empty table, with no word. References that a generator or a replayed
    CLI verb already refuses (a method's ``enum`` or ``codec``, a view's
    ``exclude_methods``, ``releases``, an ``object`` init param) are not
    repeated here.

    A value jm passes through to C is not checked, since the compiler names a
    typo in it: a function's ``max_results_param`` may be a param or any C
    constant expression.

    Checked:

    * ``[[<obj>.init_groups]] group`` against ``[[group]]``;
    * a property's ``codec``, on an object or a view, against ``[codec.*]``
      -- the replay refuses it on a ``list`` / ``dict`` property only, and
      on any other the key was read by nobody;
    * any ``enum`` key inside a handle or composer module against
      ``[[enum]]``. Found by walking the module's tables, so a table that
      grows an ``enum`` key later is covered without being listed;
    * any ``enum`` key inside a capsule module, declared or not: a capsule
      binding reads none, so the row crossed as its C ``type``;
    * a composer's ``ranged`` names, discriminant and factories
      (:func:`_composer.reference_errors`).

    Parameters
    ----------
    cfg : dict
        The merged, unfolded manifest (`load`'s).

    Returns
    -------
    list of str
        One refusal per reference, empty when every name resolves.

    >>> cfg = {"g": {"init_groups": [{"group": "nosuch"}]}}
    >>> print(reference_errors(cfg)[0])  # doctest: +NORMALIZE_WHITESPACE
    [[g.init_groups]] row 1: `group = "nosuch"` names no [[group]].
    Declared groups: (none declared).
    >>> reference_errors({**cfg, "group": [{"name": "nosuch"}]})
    []
    """
    errors: "list[str]" = []
    registry = groups(cfg)
    known_codecs = codecs(cfg)
    for comp in components(cfg):
        data = cfg[comp]  # gh-2974: tables only
        for i, row in enumerate(data.get("init_groups") or [], 1):
            name = row.get("group")
            if isinstance(name, str) and name in registry:
                continue
            what = (
                f'`group = "{name}"` names no [[group]]'
                if name
                else "no `group`, so it names no [[group]]"
            )
            errors.append(
                f"[[{comp}.init_groups]] row {i}: {what}. Declared groups: "
                f"{', '.join(sorted(registry)) or '(none declared)'}."
            )
        rows = list(data.get("properties") or [])
        for view in data.get("views") or []:
            rows += view.get("properties") or []
        for p in rows:
            name = p.get("codec")
            if name and not (isinstance(name, str) and name in known_codecs):
                errors.append(
                    f"{comp}.{p.get('name', '?')}: property references codec "
                    f"'{name}', not declared in [codec.*]."
                )

    known_enums = enums(cfg)

    def _enum_refs(node: object, where: str, reads_enum: bool) -> None:
        if isinstance(node, list):
            for i, item in enumerate(node):
                _enum_refs(item, f"{where}[{i}]", reads_enum)
        if not isinstance(node, dict):
            return
        name = node.get("enum")
        if isinstance(name, str) and name:
            at = f" ('{node['name']}')" if node.get("name") else ""
            if not reads_enum:
                errors.append(
                    f'{where}{at}: `enum = "{name}"` is not read -- a capsule'
                    " binding converts the row by its `type` alone. Drop the"
                    " key; for named choices, use a `kind = "
                    '"handle"` module.'
                )
            elif name not in known_enums:
                errors.append(
                    f'{where}{at}: `enum = "{name}"` names no [[enum]]. '
                    "Declared enums: "
                    f"{', '.join(sorted(known_enums)) or '(none declared)'}."
                )
        for key, value in node.items():
            _enum_refs(value, f"{where}.{key}", reads_enum)

    for mod in modules(cfg):
        kind = module_kind(cfg, mod)
        if kind:
            _enum_refs(cfg["module"][mod], f"module.{mod}", kind != "capsule")
        if is_composer_module(cfg, mod):
            from ._composer import reference_errors as composer_refs

            errors += composer_refs(cfg, mod)
    return errors


def _toml_string_array(items: list[str]) -> str:
    """Render a list of strings as a TOML inline array (double quotes).

    Only used for the `include = [...]` glob list, so its inputs are paths.
    gh-844 routed it through `_toml_basic_string` with the other four escapers
    anyway: it was the one that happened to be *correct*, and only because
    `json.dumps` defaults to ``ensure_ascii=True`` and so escapes ``U+007F``
    as a side effect of escaping everything non-ASCII. Correct by accident is
    the state the other four were also in until it stopped holding, and it
    cost readability — an accented character in a path came out ``\u00e9``.
    """
    return "[" + ", ".join(_toml_basic_string(s) for s in items) + "]"


def _provenance(
    root: Path,
) -> tuple[dict[str, Path], dict[str, Path], list[str]]:
    """Re-derive which file each section currently lives in.

    Returns (owners, module_owners, include_list):

    - owners[key]        — file that owns top-level object section *key*.
    - module_owners[mod] — file that owns the `[module.mod]` declaration.
      A fragment owns a module only when it declares real config for it
      (any key beyond ``functions``); a fragment that merely contributes
      ``[[module.mod.functions]]`` does not claim ownership. Modules
      declared in the manifest are owned by the manifest.
    - include_list       — the manifest's `include` list (empty for a
      single-file project)."""
    owners: dict[str, Path] = {}
    module_owners: dict[str, Path] = {}
    manifest_path = root / FILENAME
    if not manifest_path.exists():
        return owners, module_owners, []
    with manifest_path.open("rb") as f:
        manifest = tomllib.load(f)
    # Every top-level section but the three placed by other means, not only
    # components: `save` routes a `[template]` to the file that owns it, so
    # these ask "which file declares this key", which is not
    # `components()`'s question (gh-2434).
    for k in manifest:
        if k not in ("project", "module", "include"):
            owners[k] = manifest_path
    for mod in manifest.get("module", {}):
        module_owners[mod] = manifest_path
    include_list = list(manifest.get("include", []))
    for fragment_path in _resolve_includes(root, include_list):
        with fragment_path.open("rb") as f:
            fragment = tomllib.load(f)
        for k in fragment:
            if k not in ("project", "module", "include"):
                owners[k] = fragment_path
        for mod, data in fragment.get("module", {}).items():
            if isinstance(data, dict) and (set(data) - {"functions"}):
                module_owners[mod] = fragment_path
    return owners, module_owners, include_list


def _tk_value(value, _tk):
    """Convert a plain Python value into the tomlkit item it should become.

    The only interesting case is a list of dicts: assigning it directly would
    produce an inline array of inline tables (``x = [{a = 1}]``) rather than
    the repeated-table form (``[[x]]``) the manifest uses everywhere. Build an
    AoT explicitly so a newly added ``[[<comp>.warnings]]`` looks like every
    other table array in the file.
    """
    if _is_rows(value):
        aot = _tk.aot()
        for entry in value:
            aot.append(_tk_table(entry, _tk))
        return aot
    return value


def _is_rows(value) -> bool:
    """True for a non-empty list of dicts: a table array, in either layout."""
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(v, dict) for v in value)
    )


def _tk_table(entry: dict, _tk):
    """One fresh ``[[x]]`` row for *entry*, as `_tk_value` builds them."""
    tbl = _tk.table()
    for k, v in entry.items():
        tbl[k] = v
    return tbl


# -- Comment ownership in a table array (gh-1701) ---------------------------
#
# tomlkit files a comment under the table ABOVE it. In
#
#     [[obj.methods]]
#     name = "a"
#
#     # why b exists
#     [[obj.methods]]
#     name = "b"
#
# ``# why b exists`` is the last item of row ``a``'s body, and the comment
# above the FIRST row is the last item of whatever precedes the array. That
# is harmless until a row is added, removed or given a new key: delete ``b``
# and its comment stays behind to describe ``c``; append ``z`` and the text
# introducing the next section ends up above ``z``; add a key to ``a`` and it
# lands under ``# why b exists``.
#
# So before a table array is edited, every row CLAIMS the comment run that
# sits directly on its header: the run moves into the row's own
# ``trivia.indent``, which tomlkit renders immediately before ``[[...]]``.
# The text is byte-identical, and from then on a comment moves, and is
# deleted, with the row it describes. The trailing text after the LAST row
# introduces whatever follows the array, so it is handed on to whichever row
# is last after the edit.


def _container(c):
    """The Container of a Table, or *c* itself when it is one already."""
    from tomlkit.items import Table

    return c.value if isinstance(c, Table) else c


def _tail(item):
    """The Container whose trailing items render right after *item*.

    A table's trailing text lives in its own body -- unless the body ends in
    a sub-table or table array, which then owns it. A table array's is its
    last row's.
    """
    from tomlkit.items import AoT, Table

    if isinstance(item, AoT):
        return _tail(item.body[-1]) if item.body else None
    if not isinstance(item, Table):
        return None
    body = item.value.body
    if body and isinstance(body[-1][1], (Table, AoT)):
        return _tail(body[-1][1])
    return item.value


def _cut_trailing(container, stop: int, comments_only: bool) -> str:
    """Remove the keyless run ending just before *stop*; return its text.

    With *comments_only*, the run is the comment lines touching *stop*
    (a blank line ends it): a header's own comment. Otherwise it is every
    keyless item back to the last key: all the text after a table's values.
    Removed items become tomlkit ``Null`` in place, so the Container's key
    index is untouched.
    """
    from tomlkit.items import Comment, Null, Whitespace

    body = container.body
    i = stop
    while i > 0 and body[i - 1][0] is None:
        item = body[i - 1][1]
        if isinstance(item, Null):
            i -= 1
            continue
        if comments_only and not isinstance(item, Comment):
            break
        if not isinstance(item, (Comment, Whitespace)):
            break
        i -= 1
    text = "".join(item.as_string() for _, item in body[i:stop])
    for j in range(i, stop):
        body[j] = (None, Null())
    return text


def _claim_header_comments(parent, aot) -> None:
    """Move each row's header comment into that row (see the note above)."""
    from tomlkit.items import AoT, Table

    for i, row in enumerate(aot.body):
        if i:
            owner = _tail(aot.body[i - 1])
            stop = len(owner.body) if owner is not None else 0
        else:
            owner, stop = None, 0
            body = _container(parent).body
            at = next((j for j, (_, v) in enumerate(body) if v is aot), None)
            if at:
                prev_key, prev = body[at - 1]
                if prev_key is None:
                    owner, stop = _container(parent), at
                elif isinstance(prev, (Table, AoT)):
                    owner = _tail(prev)
                    stop = len(owner.body) if owner is not None else 0
        if owner is not None:
            text = _cut_trailing(owner, stop, comments_only=True)
            row.trivia.indent = text + row.trivia.indent


def _hand_on_tail(src, dst, _tk) -> None:
    """Move the text after row *src* (it introduces what follows the array)
    to the end of row *dst*, and end *src* with the blank line that
    separates two rows."""
    owner = _tail(src)
    text = _cut_trailing(owner, len(owner.body), comments_only=False)
    dst_owner = _tail(dst)
    _cut_trailing(dst_owner, len(dst_owner.body), comments_only=False)
    if text:
        dst_owner.append(None, _tk.ws(text))
    owner.append(None, _tk.nl())


# -- Splitting a manifest into fragments (gh-2437) ---------------------------


def _header_units(container, path: tuple = ()):
    """Yield ``(path, item)`` for every table and table array with a header
    of its own, in the order the document renders them.

    A super table (``module`` in ``[module.mod]``) renders no header, so its
    children are the units instead. *path* is the key path to the unit.
    """
    from tomlkit.items import AoT, Table

    for k, v in container.body:
        if k is None:
            continue
        if isinstance(v, Table) and v.is_super_table():
            yield from _header_units(v.value, path + (k.key,))
        elif isinstance(v, (Table, AoT)):
            yield path + (k.key,), v


def _claim_unit_comments(doc) -> "list[tuple[tuple, object]]":
    """Move the comment run directly above each header into that header.

    The rule is gh-1701's for a table array's rows, applied to every header
    in the file: the comment lines TOUCHING a header (no blank line between
    them and it) belong to that header, and move with it. tomlkit filed them
    as the last items of whatever renders above; after this they live in the
    unit's own ``trivia.indent`` (a table array's: its first row's), which
    tomlkit renders immediately before the header, so the text is
    byte-identical. Any other comment -- one inside a table, or one a blank
    line separates from the next header -- belongs to the table whose body
    it is in. Returns the units, in render order.
    """
    from tomlkit.items import AoT

    units = list(_header_units(doc))
    body = doc.body
    for i, (path, item) in enumerate(units):
        if i:
            owner = _tail(units[i - 1][1])
            stop = len(owner.body) if owner is not None else 0
        else:
            owner = doc
            stop = next(
                j
                for j, (k, _) in enumerate(body)
                if k is not None and k.key == path[0]
            )
        if owner is None:
            continue
        text = _cut_trailing(owner, stop, comments_only=True)
        head = item.body[0] if isinstance(item, AoT) else item
        head.trivia.indent = text + head.trivia.indent
    return units


def _parse_claimed(text: str):
    """*text* as a tomlkit document whose headers own their comments.

    Refuses when claiming changed the rendered text, so a document that
    cannot be cut without losing a byte is never cut.
    """
    import tomlkit as _tk

    doc = _tk.loads(text)
    _claim_unit_comments(doc)
    if doc.as_string() != text:
        raise Refusal(
            "could not lift the manifest's tables out unchanged; "
            "nothing was written."
        )
    return doc


def _render_cut(doc) -> str:
    """A cut document's text: no leading blank lines, one final newline."""
    return doc.as_string().lstrip("\n").rstrip("\n") + "\n"


def _refuse_changed(pairs) -> None:
    """Refuse unless each ``(text, values)`` pair parses to its values."""
    if any(tomllib.loads(t) != want for t, want in pairs):
        raise Refusal(
            "could not split the manifest without changing a value; "
            "nothing was written."
        )


def split_manifest(
    text: str, objects: "list[str]", move_modules: bool
) -> "tuple[str, dict[str, str], dict[str, str]]":
    """Cut the manifest *text* into a root file and per-component fragments,
    keeping every comment and the root file's layout.

    The one slicer behind ``migrate-to-fragments`` and ``split-objects``.
    Both rebuilt each file from plain dicts with `_dump`, which deleted every
    comment in the manifest -- 621 lines on doppler, the ones on
    ``[project]`` keys included (gh-2437). Instead the document is parsed
    once with tomlkit and each moved table is cut out of it whole: its
    header, its body, its sub-tables and table arrays, and every comment in
    them, byte for byte. The root file is the same document with those
    tables removed, so every comment and blank line it keeps is untouched.
    `set_include` then gives it the ``include`` list.

    Which comments a table takes: the run of comment lines directly above
    its header (no blank line between), and everything inside its body. A
    comment a blank line separates from the next header stays with the
    table above it, as it does when a table array row moves (gh-1701); see
    `_claim_unit_comments`.

    Parameters
    ----------
    text : str
        The manifest as it is on disk.
    objects : list of str
        The top-level component tables to move, one fragment each.
    move_modules : bool
        Move every ``[module.X]``, one fragment each. The ``module`` table
        moves whole, or not at all.

    Returns
    -------
    root : str
        The root manifest's new text, ``include`` untouched.
    object_frags : dict
        Each moved object's fragment text, by name.
    module_frags : dict
        Each moved module's fragment text, by module id.

    A table written in more than one place -- a module object's table
    between two ``[module.X]`` headers splits ``module`` in two -- is cut
    from each place, and its pieces join in file order in its fragment.

    Raises
    ------
    Refusal
        When the cut would change a value or drop a byte. Nothing is
        written.

    Examples
    --------
    >>> root, objs, mods = split_manifest(
    ...     '[project]\\nname = "p"  # why\\n\\n# the engine\\n[eng]\\n'
    ...     "x = 1\\n", ["eng"], False)
    >>> print(root, end="")
    [project]
    name = "p"  # why
    >>> print(objs["eng"], end="")
    # the engine
    [eng]
    x = 1
    """
    import tomlkit as _tk

    doc = _parse_claimed(text)

    def _entries(key: str):
        # A table may be written in more than one place: a module object's
        # table between two ``[module.X]`` headers splits ``module`` in two.
        # Each place is cut on its own, in file order.
        return [(k, v) for k, v in doc.body if k is not None and k.key == key]

    def _cut(pieces) -> str:
        # One fragment from its pieces, each a ``(key, item)`` of a fresh
        # document, a blank line between two of them.
        texts = []
        for k, v in pieces:
            frag = _tk.document()
            frag.append(k, v)
            texts.append(_render_cut(frag))
        return "\n".join(texts)

    object_frags = {comp: _cut(_entries(comp)) for comp in objects}
    for comp in objects:
        doc.remove(comp)

    by_module: dict[str, list] = {}
    if move_modules and "module" in doc:
        for _, part in _entries("module"):
            for k, v in part.value.body:
                if k is None:
                    continue
                sup = _tk.table(is_super_table=True)
                sup.append(k, v)
                by_module.setdefault(k.key, []).append(("module", sup))
        doc.remove("module")
    module_frags = {m: _cut(p) for m, p in by_module.items()}
    root = _render_cut(doc)

    # The cut is a fact, not a hope: every file parses back to exactly the
    # values the manifest held.
    data = tomllib.loads(text)
    moved = set(objects) | ({"module"} if move_modules else set())
    _refuse_changed(
        [(root, {k: v for k, v in data.items() if k not in moved})]
        + [(t, {c: data[c]}) for c, t in object_frags.items()]
        + [
            (t, {"module": {m: data["module"][m]}})
            for m, t in module_frags.items()
        ]
    )
    return root, object_frags, module_frags


def set_include(text: str, include: "list[str]") -> str:
    """Give the manifest *text* the ``include`` list *include*, keeping
    every comment.

    An existing ``include`` array is extended in place, so its own comments
    and layout survive. Otherwise the list is written after the file's
    opening comment block -- what precedes the first key once each header
    owns the comments touching it (`_claim_unit_comments`) -- and before
    everything else; with no opening block it is the first line, as a new
    manifest writes it.

    Examples
    --------
    >>> print(set_include("# header\\n\\n[project]\\n", ["a/*.toml"]),
    ...       end="")
    # header
    <BLANKLINE>
    include = ["a/*.toml"]
    <BLANKLINE>
    [project]
    """
    from tomlkit.items import Null

    doc = _parse_claimed(text)
    if "include" in doc:
        arr = doc["include"]
        for glob in include:
            if glob not in arr:
                arr.append(glob)
        out = _render_cut(doc)
    else:
        lead = []
        for j, (k, item) in enumerate(doc.body):
            if k is not None:
                break
            lead.append(item.as_string())
            doc.body[j] = (None, Null())
        out = (
            "".join(lead)
            + f"include = {_toml_string_array(include)}\n\n"
            + _render_cut(doc)
        )
    data = tomllib.loads(text)
    data["include"] = list(dict.fromkeys(data.get("include", []) + include))
    _refuse_changed([(out, data)])
    return out


def _set_key(tbl, key: str, value, _tk) -> None:
    """Assign a NEW or changed *key* on *tbl*, below the table's own values.

    tomlkit appends a new key at the END of a table's body, and the end of a
    body is where trailing text lives -- the comment introducing the next
    table, or the blank line before it -- so the key would render beneath
    it. A new plain value goes directly after the table's last plain value
    instead. A sub-table or table array keeps tomlkit's placement: its
    header must follow every plain value, and a replaced key is already
    where its author put it.
    """
    from tomlkit.items import AoT, Table

    if (
        key not in tbl
        and isinstance(tbl, Table)
        and not _is_rows(value)
        and not isinstance(value, (dict, Table, AoT))
    ):
        body = tbl.value.body
        plain = [
            i
            for i, (k, v) in enumerate(body)
            if k is not None and not isinstance(v, (Table, AoT))
        ]
        if plain and plain[-1] < len(body) - 1:
            last_key = body[plain[-1]][0]
            if not last_key.is_dotted():
                # By body index, not by key: tomlkit 0.15.3 removed the
                # private `Container._insert_after` this called, and every
                # manifest write that adds a key raised AttributeError.
                # `_insert_at` exists, with this meaning, from the 0.15.0
                # floor through 0.15.3.
                tbl.value._insert_at(plain[-1] + 1, key, _tk.item(value))
                return
    tbl[key] = _tk_value(value, _tk)


def _row_id(row) -> "str | None":
    """A row's identity for matching old rows to new: its ``name``."""
    name = row.get("name")
    return str(name) if isinstance(name, str) else None


def _sync_rows(parent, cur, rows: list, _tk, path: tuple = ()) -> bool:
    """Update the table array *cur* to *rows* row by row (gh-1701).

    *parent* is the table holding *cur*. Returns False, having changed
    nothing, when the rows cannot be matched in place (jm reordered them);
    the caller then re-emits the array whole.

    Rows are matched by ``name`` when every old and new row has a distinct
    one -- so deleting a method from the middle removes that row, not the
    last one with its neighbour's text shifted up -- and by position
    otherwise. A matched row is synced with `_sync`, so its own comments and
    every unchanged key keep their authored form; an unmatched old row is
    deleted with its comments, and a new one inserted where it falls.
    """
    from tomlkit.items import AoT, InlineTable, Table

    inline = not isinstance(cur, AoT)
    if inline and any(_is_rows(v) for r in rows for v in r.values()):
        # An inline table cannot hold a `[[x]]` array: re-emit.
        return False
    if not all(isinstance(r, (Table, InlineTable)) for r in cur):
        return False

    old_ids = [_row_id(r) for r in cur]
    new_ids = [_row_id(r) for r in rows]
    keyed = (
        None not in old_ids
        and None not in new_ids
        and len(set(old_ids)) == len(old_ids)
        and len(set(new_ids)) == len(new_ids)
    )
    if keyed:
        kept_old = [i for i in old_ids if i in set(new_ids)]
        kept_new = [i for i in new_ids if i in set(old_ids)]
        if kept_old != kept_new:
            return False
        plan = [i if i in set(old_ids) else None for i in new_ids]
        dropped = [j for j, i in enumerate(old_ids) if i not in set(new_ids)]
    else:
        n = min(len(cur), len(rows))
        plan = [True] * n + [None] * (len(rows) - n)
        dropped = list(range(n, len(cur)))

    if inline:
        for j in reversed(dropped):
            del cur[j]
        for i, row in enumerate(rows):
            if plan[i] is None:
                it = _tk.inline_table()
                it.update(row)
                cur.insert(i, it)
            elif cur[i] != row:
                _sync(cur[i], row, _tk, path)
        return True

    _claim_header_comments(parent, cur)
    last = cur[len(cur) - 1]
    for j in reversed(dropped):
        del cur[j]
    for i, row in enumerate(rows):
        if plan[i] is None:
            fresh = _tk_table(row, _tk)
            if i < len(cur):
                fresh.add(_tk.nl())
                cur.insert(i, fresh)
            else:
                cur.append(fresh)
        elif cur[i] != row:
            _sync(cur[i], row, _tk, path)
    if len(cur) and cur[len(cur) - 1] is not last:
        # The array ends on a different row now: the text that followed the
        # old last row introduces the next section, so it follows the new
        # last row. (A deleted last row's text is still in its body.)
        _hand_on_tail(last, cur[len(cur) - 1], _tk)
    return True


def _sync_in_place(parent, cur, value, _tk, path: tuple = ()) -> bool:
    """Sync *value* into *parent*'s existing item *cur* without replacing it.

    True when done. A sub-table recurses through `_sync`, and a table array
    (``[[x]]`` or an inline ``x = [{...}]``) goes row by row through
    `_sync_rows`, so only what changed is re-rendered (gh-1701). Anything
    else -- a scalar, a plain array, a change of shape -- is False, and the
    caller assigns it.
    """
    from tomlkit.items import AoT, Array, InlineTable, Table

    if isinstance(value, dict) and isinstance(cur, (Table, InlineTable)):
        if isinstance(cur, InlineTable) and any(
            _is_rows(v) for v in value.values()
        ):
            return False
        _sync(cur, value, _tk, path)
        return True
    if _is_rows(value) and (
        isinstance(cur, AoT) or (isinstance(cur, Array) and len(cur))
    ):
        return _sync_rows(parent, cur, value, _tk, path)
    return False


def _sync(tbl, new_data: dict, _tk, path: tuple = ()) -> None:
    """Update `tbl` in place to match `new_data`, touching only what changed.

    Skipping unchanged keys is load-bearing, and specifically for *layout*
    rather than comments — tomlkit does carry a key's comments across a
    same-value reassignment, so that part would survive either way. What does
    not survive is the authored shape: a hand-formatted inline array like::

        # why these links are explicit
        depends_on = [
            { name = "corr2d", link = true },
        ]

    round-trips fine when left alone, but reassigning it sends the value
    through `_tk_value`, which builds a list of dicts as an AoT — rewriting it
    as ``[[acq.depends_on]]``. Same TOML semantics, different file. Comparing
    first means an untouched key keeps exactly the form its author chose.

    A key whose value changes is updated as deeply as it can be (gh-1701):
    a sub-table recurses, and a table array is synced row by row
    (`_sync_in_place`). Replacing the whole value re-rendered it from the
    dict, which deleted every comment inside it and re-laid out every row
    the change did not touch -- appending one method to each of doppler's
    objects deleted 422 comment lines across 60 ``objects/*.toml``. Only
    a leaf that changes, or a value whose shape changes, is re-emitted in
    jm's canonical form: jm owns the value, the author owns the layout of
    everything jm did not touch.

    tomlkit items compare equal to the plain values they wrap, so this is a
    plain ``==``.

    Two kinds of key are dropped rather than written, both of which ``_dump()``
    discarded for free by only emitting keys it recognised — a sync has to skip
    them deliberately or tomlkit raises ConvertError:

    - **Runtime keys** (:func:`is_runtime_key`, asked of the table at
      *path*): transient in-memory state, not manifest data.
      ``_object._regenerate_module`` stashes ``_doc_blocks`` (parsed DoxyBlock
      objects) on the cfg for the render chain. A ``_`` key that is a name
      -- a ``reexports`` submodule such as ``_cic_design`` -- is written
      (gh-2608).
    - **None-valued**: TOML has no null, so None means "absent". Filtering it
      here lets the trailing delete-loop remove the key, which is the right
      semantics — an unset value should leave no trace in the file.
    """
    new_data = {
        k: v
        for k, v in new_data.items()
        if not is_runtime_key(path, k) and v is not None
    }
    for k, v in new_data.items():
        # Unchanged → leave the parsed item, and its comments, exactly as
        # authored. tomlkit items compare equal to the plain values they wrap.
        if k in tbl and tbl[k] == v:
            continue
        if k in tbl and _sync_in_place(tbl, tbl[k], v, _tk, path + (k,)):
            continue
        _set_key(tbl, k, v, _tk)
    for k in list(tbl.keys()):
        if k not in new_data:
            del tbl[k]


_SCRATCH_WRITES = False


@contextmanager
def scratch_writes() -> "Iterator[None]":
    """Write manifests with the plain dumper for the duration (gh-698).

    ``_write_doc`` round-trips an existing file through tomlkit so a user's
    comments, key order and array layout survive a mutating command. That is
    the right default and gh-491 exists because it once wasn't — but it is
    ``O(file_size)`` on every save, and ``apply``'s replay calls one mutating
    command **per method**, each of which reloads and rewrites the *whole*
    manifest. The product is quadratic: doppler's 67 KB manifest never
    finished, and a synthetic 48-method project spends a third of its apply
    inside tomlkit.

    Inside a replay that work buys nothing. The tree being written is a
    throwaway scratch root that the replay itself just synthesized from
    ``cfg``, so every "comment" tomlkit is carefully preserving was emitted by
    ``_dump()`` moments earlier. ``_apply`` never copies the scratch manifest
    back either — it is in ``_SKIP_FILES`` — so the formatting difference
    cannot reach the user's tree.

    Scoped as a context manager rather than a parameter because ``save`` is
    called from deep inside each command module; the flag's honest scope is
    "we are materializing a scratch tree", which is exactly one call site.
    """
    global _SCRATCH_WRITES
    prev = _SCRATCH_WRITES
    _SCRATCH_WRITES = True
    try:
        yield
    finally:
        _SCRATCH_WRITES = prev


# gh-1549, gh-3003: the complete manifest a replay reads OTHER components
# from. None means "the cfg you were handed", which is every path except a
# replay.
_REPLAY_MANIFEST: "dict | None" = None


@contextmanager
def replay_manifest(cfg: dict) -> "Iterator[None]":
    """Read other components' declarations from *cfg*, the whole manifest.

    The fourth member of the replay-scope family (`scratch_writes`,
    `deferred_save`, ``_object.deferred_module_regen``), and scoped the same
    way for the same reason: the readers are reached from deep inside the
    render paths, and the honest scope is "we are replaying".

    ``apply`` replays components one at a time into a scratch tree, and each
    render reads the scratch manifest, which holds only what has been
    replayed so far -- and never holds a ``kind`` module or a
    ``no_generate`` module's object. So anything one component reads of
    ANOTHER must come from the complete source manifest, or the answer
    depends on declaration order:

    - gh-1549, `transitive_dep_cores`: a dependency declared later had no
      ``depends_on`` edges yet, so the link closure stopped at it;
    - gh-3003, `resolve_object_ref` and `object_ref_import`: a producer
      replayed later "published no capsule", so ``apply`` and ``status``
      refused a view that ``jm view`` had accepted.

    A reader asks :func:`declared_manifest`. The consuming component's own
    entries are still passed in by each caller.
    """
    global _REPLAY_MANIFEST
    prev = _REPLAY_MANIFEST
    _REPLAY_MANIFEST = cfg
    try:
        yield
    finally:
        _REPLAY_MANIFEST = prev


def declared_manifest(cfg: dict) -> dict:
    """The manifest to read another component's declarations from.

    *cfg*, except inside :func:`replay_manifest`, where it is the complete
    one the replay is rebuilding.

    >>> part, whole = {"a": {}}, {"a": {}, "b": {}}
    >>> declared_manifest(part) is part
    True
    >>> with replay_manifest(whole):
    ...     declared_manifest(part) is whole
    True
    """
    return cfg if _REPLAY_MANIFEST is None else _REPLAY_MANIFEST


# gh-764: root -> the config `save()` would have written, when deferring.
# None means "write through", which is every path except a replay.
_DEFERRED: "dict[Path, dict] | None" = None


def _deferral_key(root: Path) -> Path:
    """Normalise *root* so a relative and an absolute path share a cache slot."""
    return Path(root).resolve()


@contextmanager
def deferred_save() -> "Iterator[None]":
    """Coalesce every manifest write in this scope into one flush (gh-764).

    The third member of the family `scratch_writes` and
    ``_object.deferred_module_regen`` started (gh-698), and the same shape:
    ``apply``'s replay runs one mutating command per object, method, property
    and function, and each one ends by writing the whole manifest.

    gh-698 removed most of that cost — but only behind a guard. `scratch_writes`
    swaps the tomlkit round-trip for the plain `_dump`, *if* `_round_trips`
    confirms `_dump` reproduced the config. `_dump` was hand-written per
    section kind and not total: it dropped ``[codec.X]`` outright and rendered
    a list value as its Python repr. A project with either — doppler has both —
    failed the guard on **every** save and paid the full tomlkit path
    regardless. 718 saves, 2.48 million tomlkit ``__setitem__`` calls, 87% of a
    90-second apply.

    Deferring sidesteps that entirely: with one write instead of 718, even the
    expensive path costs ~0.13 s, and `_dump`'s totality stops being a
    performance question. (It was a correctness one — gh-763, gh-2045.)

    Safe here because the tree being written is the **throwaway scaffold** the
    replay just synthesized from ``cfg``:

    - nothing outside the replay reads it, and the two readers inside it
      (`_apply._replay`'s ``C.load(temp_root)`` calls) are served from the
      cache, so they observe exactly what a write-through would have given;
    - the scratch manifest is in ``_apply._SKIP_FILES``, so it is never copied
      back and never part of what ``jm status`` byte-compares. Its intermediate
      states — and its final formatting — are unobservable.

    Only the end state has to be right, and one flush produces it.

    Configs are deep-copied in and out so `load` keeps returning a dict the
    caller owns, exactly as parsing from disk does. That costs ~2.9 ms on
    doppler against the ~127 ms it replaces, and it means a caller that loads,
    mutates and then decides *not* to save cannot corrupt the pending write.
    """
    global _DEFERRED
    prev = _DEFERRED
    _DEFERRED = {}
    try:
        yield
    except BaseException:
        # gh-1037: an aborted body has no final state to write, and this is
        # the sibling of `_object.deferred_module_regen` -- where flushing
        # through an abort raised from the flush itself and REPLACED the real
        # exception with a false one. Nothing reads the scratch manifest after
        # the abort, so the pending write is dropped rather than performed.
        _DEFERRED = prev
        raise
    pending, _DEFERRED = _DEFERRED, prev
    # Restored first, so these are real writes (or, when nested, fold into
    # the enclosing deferral rather than escaping it).
    for pending_root, pending_cfg in pending.items():
        save(pending_root, pending_cfg)


def _round_trips(text: str, cfg: dict, include_list: list[str] | None) -> bool:
    """True when *text* parses back to exactly the config it was dumped from.

    The guard for the ``scratch_writes`` fast path (gh-698). Comparing the
    reparsed document against *cfg* caught every section kind ``_dump`` did
    not know how to render — the way it silently dropped ``[codec.X]`` —
    instead of trusting a hand-written serializer to be total. Since gh-2045
    `_dump` checks itself; what this still catches is *cfg* holding what
    `_dump` leaves out on purpose (`_declared`).
    """
    try:
        got = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return False
    want = dict(cfg)
    if include_list:
        want["include"] = list(include_list)
    return got == want


def _matches_on_disk(
    path: Path, cfg: dict, include_list: list[str] | None
) -> bool:
    """True when *path* already parses to exactly *cfg* (plus *include_list*).

    gh-764. Shares `_round_trips`'s comparison rather than restating it — the
    question is identical ("does this text mean exactly this config?"), only
    the source of the text differs.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return _round_trips(text, cfg, include_list)


def _write_doc(path: Path, cfg: dict, include_list: list[str] | None) -> None:
    """Write cfg to path, preserving what the user wrote (gh-491).

    For an existing file every section — ``[project]``, ``[module.X]``, the
    ``include`` key, *and* the component sections — is updated in place with
    tomlkit, so comments, key order and array layout survive. Only keys whose
    values actually changed are rewritten.

    This previously rebuilt component sections from ``_dump()`` on the grounds
    that "comment preservation inside repeated-table arrays is impractical with
    tomlkit". It isn't: tomlkit round-trips an AoT byte-for-byte and appends a
    new one without disturbing its neighbours. But component sections are where
    the prose lives — a manifest documents *why* a component links what it
    links — so re-dumping them meant one ``jm warning`` stripped every comment
    from every ``objects/*.toml`` in the project (see gh-491, found in doppler:
    49 files, all prose gone, as a side effect of declaring one warning).

    Falls back silently to plain ``_dump()`` if tomlkit is not installed
    (just-buildit does not propagate ``[project].dependencies`` to the wheel,
    so tomlkit may be absent in tool-installed environments).

    For brand-new files the output is byte-identical to plain ``_dump()`` —
    there is nothing to preserve, and the whole test suite pins that text.
    """

    if not path.exists():
        text = _dump(cfg)
        if include_list:
            text = f"include = {_toml_string_array(include_list)}\n\n" + text
        _textio.write_text(path, text)
        return

    # gh-764: the file may already say exactly this. `save` rewrites *every*
    # destination the project has — 70 files on doppler for a one-property
    # change — and 69 of them come back byte-identical after a tomlkit
    # round-trip costing ~11 ms each. tomllib answers "is it already right?"
    # in ~0.8 ms, so asking is ~14x cheaper than answering by rewriting.
    #
    # Skipping is not a trade against gh-491's layout preservation, it is the
    # same goal reached sooner: `_sync` deliberately leaves unchanged keys
    # alone so an author's formatting survives, and a file that already parses
    # to *cfg* has no changed keys to apply.
    if _matches_on_disk(path, cfg, include_list):
        return

    if _SCRATCH_WRITES:
        # gh-698: `_dump` is ~5x cheaper than building and dumping a tomlkit
        # document. It was hand-written per section kind and NOT total -- it
        # silently omitted `[codec.X]` -- so it is used only when the text
        # demonstrably round-trips. Since gh-2045 it writes every key or
        # refuses, but *cfg* may still carry what it deliberately leaves out
        # (`_declared`: runtime `_` keys, None), and then the comparison
        # below sends the write to tomlkit, which drops the same keys.
        #
        # The check is cheap (tomllib is the C parser) and turns "is `_dump`
        # faithful for this cfg?" from an assumption into a fact, per write.
        text = _dump(cfg)
        if include_list:
            text = f"include = {_toml_string_array(include_list)}\n\n" + text
        if _round_trips(text, cfg, include_list):
            _textio.write_text(path, text)
            return

    try:
        import tomlkit as _tk
    except ModuleNotFoundError:
        # tomlkit not available — fall back to full rewrite (no comment preservation)
        text = _dump(cfg)
        if include_list:
            text = f"include = {_toml_string_array(include_list)}\n\n" + text
        _textio.write_text(path, text)
        return

    # gh-698: parsing the existing file is the expensive half of a save, and
    # under `scratch_writes` there is nothing in it worth preserving. Syncing
    # into an EMPTY document runs the identical section logic below — which is
    # generic over every top-level key — so the result is faithful; it simply
    # carries no comments, which a scratch tree never had.
    #
    # Note this is *not* the same as taking the `_dump` fast path above: that
    # dumper was hand-written per section kind and silently omitted
    # `[codec.X]`, so using it here dropped codecs from the replayed manifest
    # and every later step lost them (before gh-2045 made it one writer).
    doc = (
        _tk.document()
        if _SCRATCH_WRITES
        else _tk.loads(path.read_text(encoding="utf-8"))
    )

    # -- include list ---------------------------------------------------------
    if include_list is not None:
        if "include" not in doc or doc["include"] != include_list:
            arr = _tk.array()
            for item in include_list:
                arr.append(item)
            doc["include"] = arr
    elif "include" in doc:
        del doc["include"]

    # -- [project] ------------------------------------------------------------
    new_proj = cfg.get("project")
    if new_proj:
        if "project" not in doc:
            doc.add("project", _tk.table())
        _sync(doc["project"], new_proj, _tk, ("project",))
    elif "project" in doc:
        del doc["project"]

    # -- [module.X] -----------------------------------------------------------
    new_mod = cfg.get("module", {})
    if "module" not in doc:
        if new_mod:
            doc.add("module", _tk.table())
    if "module" in doc:
        mod_tbl = doc["module"]
        for mod, data in new_mod.items():
            if mod not in mod_tbl:
                mod_tbl.add(mod, _tk.table())
            _sync(mod_tbl[mod], data, _tk, ("module", mod))
        for mod in list(mod_tbl.keys()):
            if mod not in new_mod:
                del mod_tbl[mod]
        if not new_mod:
            del doc["module"]

    # -- component sections (gh-491) ------------------------------------------
    # Synced in place, not stripped and re-dumped. This is where the prose
    # lives — a manifest documents *why* a component links what it links — and
    # re-dumping deleted all of it. An unchanged component is not touched at
    # all, so the common case (declare one warning on one object) leaves every
    # other component's text byte-identical.
    # Every top-level section this file carries but the three handled above,
    # not only components: `[[enum]]`, `[codec]`, `[[app]]` and `[[group]]`
    # are synced here too, so this is deliberately not `components()`
    # (gh-2434).
    new_comps = {
        k: v
        for k, v in cfg.items()
        if k not in ("project", "module", "include")
    }
    for comp, data in new_comps.items():
        if not isinstance(data, dict):
            # Not every top-level key is a table: `enum` is a top-level AoT
            # ([[enum]] name/values). It is synced row by row like any other
            # table array, and assigned whole only when it cannot be.
            if comp in doc and doc[comp] == data:
                continue
            if comp not in doc or not _sync_in_place(
                doc, doc[comp], data, _tk, (comp,)
            ):
                doc[comp] = _tk_value(data, _tk)
            continue
        if comp not in doc:
            doc.add(comp, _tk.table())
        _sync(doc[comp], data, _tk, (comp,))
    for k in list(doc.keys()):
        if k not in ("project", "module", "include") and k not in new_comps:
            del doc[k]

    # The whole document now round-trips through tomlkit — there is no longer a
    # _dump()-generated body to staple onto a preserved header.
    _textio.write_text(path, _tk.dumps(doc).rstrip("\n") + "\n")


def _without_group_expansion(cfg: dict) -> dict:
    """*cfg* with every group-instantiated ``init_param`` removed.

    A shallow rebuild rather than a deep copy: only the component dicts that
    actually carry a grouped param are rewritten, so a manifest with no
    groups is returned with its own sub-objects untouched and the write path
    behaves exactly as it did before gh-999.

    The caller's dict is never mutated. `save` is called with the live
    config, and commands keep using it afterwards — contracting in place
    would delete params from a manifest the caller is still rendering from.
    """
    if not cfg.get("group"):
        return cfg
    out = dict(cfg)
    for key, data in cfg.items():
        if not isinstance(data, dict):
            continue
        params = data.get("init_params")
        if not params or not any(
            p.get(GROUP_ORIGIN_KEY) for p in params if isinstance(p, dict)
        ):
            continue
        kept = [
            p
            for p in params
            if not (isinstance(p, dict) and p.get(GROUP_ORIGIN_KEY))
        ]
        section = dict(data)
        if kept:
            section["init_params"] = kept
        else:
            section.pop("init_params", None)
        out[key] = section
    return out


def _without_deferred_version(cfg: dict) -> dict:
    """*cfg* with a `pyproject.toml`-resolved ``[project] version`` removed.

    The `save` half of the gh-1283 pair: what `load` unfolds, `save` folds
    back, so a deferred version round-trips as the *absence* the author
    wrote. Both the marker and the resolved number come out — `_dump`
    writes every key it is given but a ``_`` one, so leaving the number
    behind puts the carrier straight back into the manifest.

    A manifest that declares its own version carries no marker and is
    returned untouched, so the write path is byte-identical to before.

    The caller's dict is never mutated, for the reason
    `_without_group_expansion` gives: `save` is called with the live config
    and commands keep rendering from it afterwards.
    """
    proj = cfg.get("project")
    if not isinstance(proj, dict) or not proj.get(VERSION_DEFERRED_KEY):
        return cfg
    section = dict(proj)
    section.pop(VERSION_DEFERRED_KEY, None)
    section.pop("version", None)
    out = dict(cfg)
    out["project"] = section
    return out


def save(root: Path, cfg: dict) -> None:
    """Write cfg back to disk, routing each top-level object section to
    the file that owns it on disk. `[project]` / `[module.X]` always
    live in the manifest. New objects go to `objects/<name>.toml` when
    the project uses the split layout, or to the manifest otherwise.
    A fragment file that ends up with no sections is deleted."""
    # gh-2974: first, a top-level key that is not a table, as `load` does:
    # every check below reads each component as a table.
    stray = root_key_errors(cfg)
    if stray:
        _refuse(stray)
    # gh-910: the name gate, here because this is the one place every
    # manifest write passes through. Ahead of the `deferred_save` return so a
    # bad name is refused at the command that declares it, not hundreds of
    # deferred mutations later when the scope exits and the author has to work
    # out which one it was.
    require_declared_names(cfg)
    # gh-2941: the caller's dict, which the enum record below updates; the
    # folds that follow rebind `cfg` to copies.
    written = cfg
    # gh-2215: and the cycle `load` refuses, so the command whose edge
    # closes one (`jm object --init-param x:object:<y>`, `jm view`) is
    # refused too, and the mutating-command undo (gh-1867) puts back what
    # it had written.
    cycles = object_ref_cycles(cfg)
    if cycles:
        raise Refusal("\n".join(cycles))
    # gh-2112: and a name declared twice in one C list, for the same reason.
    dupes = duplicate_name_errors(cfg) + shared_record_errors(cfg)
    if dupes:
        _refuse(dupes)
    # gh-2142: and two owners of one native name, for the same reason.
    clashes = namespace_errors(cfg)
    if clashes:
        _refuse(clashes)
    # gh-2948: and two enums published as one attribute, so the command
    # that would make the second is the one refused.
    from ._enumc import attribute_errors

    same_attribute = attribute_errors(cfg)
    if same_attribute:
        _refuse(same_attribute)
    # gh-2926: and a derived name in CPython's namespace, for the same one.
    from ._csym import reserved_errors

    reserved = reserved_errors(cfg)
    if reserved:
        _refuse(reserved)
    # gh-2927: a module member is a component, so an entry naming no table
    # refers to nothing -- and every reader built a default object for it.
    ghosts = member_table_errors(cfg)
    if ghosts:
        _refuse(ghosts)
    # gh-999: contract the group expansion, HERE, for the same reason `load`
    # expands there — this is the one place every manifest write passes
    # through. `save` and `load` are the symmetric pair: what `load` unfolds,
    # `save` folds back, and nothing in between has to know.
    #
    # Not optional, and not a detail. The tomlkit layout-preserving writer
    # drops the `_group` marker (underscore keys are transient in-memory
    # state) and writes the param anyway — so without this, `jm property` on
    # an object with one group wrote the expansion out BESIDE the group rows,
    # and the next `load` expanded the group on top of its own output. The
    # feature corrupts the manifest on the first mutating command. Found by
    # sabotaging the writer guard and watching the suite stay green, which is
    # what a test asserting only `jm apply` could never see.
    cfg = _without_group_expansion(cfg)
    # gh-2208: and the `extra_args` rename, ahead of the template fold so
    # an instance compares against its template in the author's spelling.
    cfg = _with_params_synonym(cfg)
    # gh-1310: and the template expansion, after the group fold so an
    # instance compares against its template with its groups folded too.
    cfg = _without_template_expansion(cfg)
    # gh-1283: and the deferred version, for the same reason and in the same
    # place -- ahead of the `deferred_save` cache below, so a batched write
    # folds back too rather than persisting the resolution at scope exit.
    cfg = _without_deferred_version(cfg)
    # gh-764: under `deferred_save()` this becomes a cache update; the single
    # real write happens when that scope exits.
    #
    # Deferred only once the manifest exists. A dozen commands gate on
    # `(root / FILENAME).exists()` rather than on a load, so the scaffold's
    # very first save has to reach disk or every replay step after it exits
    # with "no just-makeit.toml found". That write is the bootstrap one; the
    # hundreds that follow are what this exists to collapse.
    if _DEFERRED is not None and (root / FILENAME).exists():
        _DEFERRED[_deferral_key(root)] = _copy.deepcopy(cfg)
        return
    manifest_path = root / FILENAME
    owners, module_owners, include_list = _provenance(root)
    split_layout = bool(include_list)

    # Group every section in cfg by destination file. Objects route to
    # their owning fragment (or objects/<name>.toml when new in a split
    # project); modules route to their owning fragment (or
    # modules/<name>.toml when new in a split project) instead of always
    # the manifest, so the fragment layout survives a mutating command.
    by_file: dict[Path, dict] = {}
    for key, value in cfg.items():
        if key in NOT_COMPONENTS:
            # Each is placed below: `project`, `app`, `enum`, `codec` and
            # `group` in the manifest, `template` with its owner, `module`
            # per module (gh-2434: `group` was missing here, so a new one in
            # a split project was written to objects/group.toml too).
            continue
        if key in owners:
            dst = owners[key]
        elif split_layout:
            dst = root / "objects" / f"{key}.toml"
        else:
            dst = manifest_path
        by_file.setdefault(dst, {})[key] = value

    for mod, data in cfg.get("module", {}).items():
        if mod in module_owners:
            dst = module_owners[mod]
        elif split_layout:
            dst = module_fragment(root, mod)
        else:
            dst = manifest_path
        by_file.setdefault(dst, {}).setdefault("module", {})[mod] = data

    # Manifest always carries [project] / include + whatever object and
    # module sections route to it.
    manifest_content: dict = {}
    if "project" in cfg:
        manifest_content["project"] = cfg["project"]
    if cfg.get("app"):
        # gh-190: the apps live in the manifest ([[app]] since gh-2074).
        manifest_content["app"] = cfg["app"]
    if cfg.get("enum"):
        manifest_content["enum"] = cfg["enum"]  # [[enum]] SSOT, manifest-owned
    if cfg.get("codec"):
        manifest_content["codec"] = cfg[
            "codec"
        ]  # [codec.X] SSOT, manifest-owned
    if cfg.get("group"):
        # gh-999: [[group]] SSOT, manifest-owned — like [[enum]] beside it, a
        # group is referenced BY NAME from component tables in any fragment,
        # so it cannot live in one of them.
        manifest_content["group"] = cfg["group"]
    if cfg.get("template"):
        # gh-1310: a template stays where it was declared -- the manifest, or
        # the fragment that owns it.
        by_file.setdefault(owners.get("template", manifest_path), {})[
            "template"
        ] = cfg["template"]
    manifest_content.update(by_file.get(manifest_path, {}))

    _write_doc(manifest_path, manifest_content, include_list or None)
    # gh-2941: the enum record, kept by every write as `apply` keeps it --
    # recorded, extended by an append, never moved by a renumbering.
    _write_enum_record(manifest_path, written)

    # Each fragment file gets only its remaining sections; an empty
    # fragment is removed.
    seen_fragments = {
        fp
        for fp in list(owners.values()) + list(module_owners.values())
        if fp != manifest_path
    }
    for fragment_path in seen_fragments:
        sections = by_file.get(fragment_path, {})
        if sections:
            fragment_path.parent.mkdir(parents=True, exist_ok=True)
            _write_doc(fragment_path, sections, None)
        else:
            if LK.linked_on(fragment_path) is not None:
                # gh-2947: nothing is deleted through a link; the fragment
                # is emptied, so nothing declares the sections any more.
                # One outside the project is refused by that write.
                if fragment_path.is_file() and fragment_path.read_bytes():
                    _textio.write_text(fragment_path, "")
                    print(
                        f"  empty   {fragment_path}  (behind a symlink;"
                        " nothing it declared is left)"
                    )
            else:
                fragment_path.unlink(missing_ok=True)
                # gh-2095: a write the merged manifest depends on, and the
                # only one here that is not a `_textio.write_text`.
                _textio.wrote_toml()

    # Brand-new fragment files (new object/module in a split project).
    for fragment_path, sections in by_file.items():
        if fragment_path == manifest_path:
            continue
        if fragment_path in seen_fragments:
            continue
        fragment_path.parent.mkdir(parents=True, exist_ok=True)
        _write_doc(fragment_path, sections, None)


#: Top-level manifest sections that are NOT components. Named here rather than
#: spelled inline, because "a component is every top-level key that is not one
#: of these" is the definition, and a new section missing from the list is
#: silently treated as an object — which is how `[[group]]` first reached
#: `manifest_type_errors` as `cfg["group"].get(...)` on a list (gh-999).
RESERVED_SECTIONS = (
    "project",
    "module",
    "app",
    "enum",
    "codec",
    "group",
    "template",
)

#: The top-level keys that are not components: the reserved sections and
#: `include`, the manifest's fragment list. A loaded project has no
#: `include`, but a raw manifest (`load_manifest`) does, and its readers
#: spelled their own copy of this -- `migrate-to-fragments`'s lacked
#: `[[enum]]` and `[codec]` and filed them under objects/ (gh-2434).
NOT_COMPONENTS = (*RESERVED_SECTIONS, "include")


def components(cfg: dict) -> list[str]:
    """Return a manifest's component names, in manifest order.

    Public as ``just_makeit.components`` (gh-2452): this function,
    re-exported, not a copy. A component is every top-level table but
    jm's reserved sections (``[project]``, ``[module.X]``, ``[[enum]]``,
    ``[codec]``, ...) and the ``include`` list of fragment globs. That
    covers every
    object -- standalone, in a module, or in a fragment no module lists
    -- so the union of the ``[module.X] objects`` lists is not the same
    answer, and a script that spells its own copy of the reserved set
    drifts the day jm adds a section (gh-2434).

    Parameters
    ----------
    cfg : dict
        A manifest: what ``just_makeit.load_manifest`` returns, or a raw
        parse of ``just-makeit.toml``, which may still hold ``include``.

    Returns
    -------
    list of str
        The component names, in the order *cfg* holds them: a new list
        on every call, and *cfg* is not changed.

    Examples
    --------
    On a ``just_makeit.load_manifest`` result, where ``fir`` and
    ``solo`` live in fragments and no module lists ``solo``:

    >>> import pathlib, shutil, tempfile
    >>> from just_makeit import components, load_manifest
    >>> root = pathlib.Path(tempfile.mkdtemp())
    >>> _ = (root / "just-makeit.toml").write_text(
    ...     'include = ["objects/*.toml"]\\n'
    ...     '[project]\\nname = "demo"\\nversion = "0.1.0"\\n'
    ...     '[module.filter]\\nobjects = ["fir"]\\n'
    ... )
    >>> (root / "objects").mkdir()
    >>> for name in ("fir", "solo"):
    ...     _ = (root / "objects" / f"{name}.toml").write_text(
    ...         f'[{name}]\\narg_type = "float"\\nreturn_type = "float"\\n'
    ...     )
    >>> sorted(components(load_manifest(root)))
    ['fir', 'solo']
    >>> shutil.rmtree(root)

    A raw manifest alike:

    >>> components({"include": ["objects/*.toml"], "project": {},
    ...             "enum": [], "fir": {}})
    ['fir']

    A top-level key that is not a table is not a component (gh-2974):
    ``load_manifest`` refuses one, naming it, and a raw manifest's is left
    out rather than handed to a reader that calls ``.get`` on it.

    >>> components({"record_name": "WidgetStats", "fir": {}})
    ['fir']
    """
    return [
        k
        for k, v in cfg.items()
        if k not in NOT_COMPONENTS and isinstance(v, dict)
    ]


def root_key_errors(cfg: dict, source: "Path | None" = None) -> "list[str]":
    """Every top-level key that is neither a reserved section nor a table
    (gh-2974).

    A manifest's root holds jm's reserved sections (``[project]``,
    ``[module.X]``, ``[[enum]]``, ... and the ``include`` list) and one
    table per component; nothing else. A bare ``record_name =
    "WidgetStats"`` above the first table, or a ``[[widget]]`` array of
    tables, belongs to no component and is no setting jm has, so it
    declares nothing. 0.139.1 ignored one in silence; 0.140.0 handed it to
    every reader of :func:`components`, which called ``.get`` on a str. A
    name that refers to nothing is refused (gh-1914's rule, gh-2927's
    shape), by `load` and by `save` alike, naming the key -- and, given
    *source*, by `_merge_fragment` and `jm apply <fragment>`, each sentence
    prefixed with the fragment's path, so the author is told which file.

    >>> root_key_errors({"project": {}, "fir": {}, "include": []})
    []
    >>> print(root_key_errors({"record_name": "WidgetStats"})[0])
    top-level key 'record_name' holds a string, not a table, so it \
declares nothing: a manifest's root holds only [project], [module.X], \
jm's other reserved sections and one [<component>] table per component. \
Move it into the table it belongs to, or remove it.
    >>> print(root_key_errors({"widget": [{"a": 1}]})[0].split(":")[0])
    top-level key 'widget' holds an array of tables, not a table, so it \
declares nothing
    >>> print(root_key_errors({"n": 1}, Path("objects/w.toml"))[0][:39])
    objects/w.toml: top-level key 'n' holds
    """
    where = f"{source}: " if source is not None else ""
    kinds = {bool: "a boolean", int: "an integer", float: "a float"}
    out: "list[str]" = []
    for key, value in cfg.items():
        if key in NOT_COMPONENTS or isinstance(value, dict):
            continue
        if isinstance(value, str):
            kind = "a string"
        elif isinstance(value, list):
            tables = bool(value) and all(isinstance(v, dict) for v in value)
            kind = "an array of tables" if tables else "an array"
        else:
            kind = kinds.get(type(value), "a date or time")
        out.append(
            f"{where}top-level key '{key}' holds {kind}, not a table, so"
            " it declares nothing: a manifest's root holds only [project],"
            " [module.X], jm's other reserved sections and one"
            " [<component>] table per component. Move it into the table"
            " it belongs to, or remove it."
        )
    return out


def declared_methods(cfg: dict) -> "list[tuple[str, dict]]":
    """Every object's and view's ``[[...methods]]`` row, with its table.

    The one walk the load-time param checks share (`_retain.errors`,
    `_context/_parse.required_errors`): two copies of it, each skipping a
    malformed entry, is the pair that drifts the day views gain a sibling.
    Entries that are not tables -- a non-table method or view -- are
    skipped here, for the key walk to name; a stray top-level scalar is
    not a component (gh-2974), and `load` refuses it.

    Examples
    --------
    >>> cfg = {
    ...     "o": {"methods": [{"name": "a"}, 1],
    ...           "views": [{"methods": [{"name": "b"}]}, "v"]},
    ...     "stray": 1,
    ... }
    >>> [(t, m["name"]) for t, m in declared_methods(cfg)]
    [('o.methods', 'a'), ('o.views.methods', 'b')]
    """
    out: "list[tuple[str, dict]]" = []
    for comp in components(cfg):
        body = cfg[comp]  # gh-2974: tables only
        out += [
            (f"{comp}.methods", m)
            for m in body.get("methods") or []
            if isinstance(m, dict)
        ]
        for v in body.get("views") or []:
            if isinstance(v, dict):
                out += [
                    (f"{comp}.views.methods", m)
                    for m in v.get("methods") or []
                    if isinstance(m, dict)
                ]
    return out


#: A method's synonym for ``params`` (gh-123), and the runtime key that
#: remembers a row spelled it. `load` reads every ``extra_args`` row as
#: ``params`` (`unify_params_synonym`) and `save` writes it back as the
#: author spelled it (`_with_params_synonym`), so no reader in between ever
#: sees two spellings (gh-2208).
PARAMS_SYNONYM = "extra_args"
PARAMS_SPELLED_KEY = "_params_spelled"


def _renamed(row: dict, old: str, new: str) -> dict:
    """*row* with key *old* renamed *new*, in *old*'s place."""
    return {(new if k == old else k): v for k, v in row.items()}


def unify_params_synonym(cfg: dict) -> "list[str]":
    """Read every method row's ``extra_args`` as ``params``, in place.

    gh-2208. ``extra_args`` is the synonym `jm method --extra-arg` and the
    docs offer for ``params``. Only ``_apply._replay_method`` translated it,
    so every other reader -- the glue re-render `apply` runs once the sacred
    header carries an authored block, the ``.pyi`` writers, ``jm script``,
    the load-time checks -- read ``params`` alone and dropped the argument:
    the binding called the kernel with too few arguments and ``status``
    agreed with it. One rename here, in the place every reader passes
    through, is the whole translation; `save` folds it back
    (`_with_params_synonym`), so the manifest keeps the author's spelling.

    Walks `declared_methods` -- every object's and view's method rows, the
    tables `_keys.METHOD_KEYS` describes. Idempotent: a row already read
    carries no ``extra_args``.

    Returns
    -------
    list of str
        One refusal per row declaring both spellings: they name one list,
        and which of two a reader took was a coin each reader tossed
        differently.

    Examples
    --------
    >>> cfg = {"o": {"methods": [{"name": "m",
    ...        "extra_args": [{"name": "k", "type": "int"}]}]}}
    >>> unify_params_synonym(cfg)
    []
    >>> row = cfg["o"]["methods"][0]
    >>> row["params"], row[PARAMS_SPELLED_KEY], "extra_args" in row
    ([{'name': 'k', 'type': 'int'}], 'extra_args', False)
    >>> unify_params_synonym({"o": {"methods": [{"name": "m",
    ...     "params": [], "extra_args": []}]}})[0][:40]
    "o.methods 'm' declares both params and e"
    """
    errors: "list[str]" = []
    for table, m in declared_methods(cfg):
        if PARAMS_SYNONYM not in m:
            continue
        if "params" in m:
            errors.append(
                f"{table} {m.get('name', '?')!r} declares both params and "
                f"{PARAMS_SYNONYM}: they are one list under two names; "
                f"declare it once."
            )
            continue
        unified = _renamed(m, PARAMS_SYNONYM, "params")
        m.clear()
        m.update(unified, **{PARAMS_SPELLED_KEY: PARAMS_SYNONYM})
    return errors


def _with_params_synonym(cfg: dict) -> dict:
    """*cfg* with each row `unify_params_synonym` renamed spelled back.

    The `save` half of the gh-2208 pair, like `_without_group_expansion`:
    the caller's dict is never mutated, because commands keep rendering
    from it after they save. A manifest with no such row is returned as is.
    """
    if not any(PARAMS_SPELLED_KEY in m for _, m in declared_methods(cfg)):
        return cfg
    out = _copy.deepcopy(cfg)
    for _, m in declared_methods(out):
        if m.pop(PARAMS_SPELLED_KEY, None) == PARAMS_SYNONYM:
            folded = _renamed(m, "params", PARAMS_SYNONYM)
            m.clear()
            m.update(folded)
    return out


def modules(cfg: dict) -> list[str]:
    """Return names of explicitly defined multi-object modules."""
    return list(cfg.get("module", {}).keys())


def module_objects(cfg: dict, module: str) -> list[str]:
    """Return the object names belonging to the given module."""
    return list(cfg.get("module", {}).get(module, {}).get("objects", []))


def with_module_member(cfg: dict, module: "str | None", obj: str) -> dict:
    """*cfg* as it reads once *obj* is a member of *module* -- *cfg* itself
    when *module* is falsy or already lists it. A copy; *cfg* is untouched.

    For a writer that places an object's files before the manifest records
    the membership (gh-2427: in the nested layout the module decides where
    the object's header goes, `_incpath.core_dir`).

    >>> with_module_member({"module": {"m": {"objects": []}}}, "m", "x")
    {'module': {'m': {'objects': ['x']}}}
    """
    if not module or obj in module_objects(cfg, module):
        return cfg
    mods = dict(cfg.get("module") or {})
    entry = dict(mods.get(module) or {})
    entry["objects"] = [*module_objects(cfg, module), obj]
    mods[module] = entry
    return {**cfg, "module": mods}


def component_module(cfg: dict, component: str) -> str | None:
    """Return the module that owns this component, or None if self-contained."""
    for mod, data in cfg.get("module", {}).items():
        if component in data.get("objects", []):
            return mod
    return None


def object_order(cfg: dict) -> list[str]:
    """Every generated object, in the one order jm lists them (gh-1985).

    Standalone objects first, in manifest order, then each module's objects,
    module by module -- the order `apply`'s replay has always materialized
    them in. A ``no_generate`` module contributes none: the replay builds
    nothing of it.

    This is the order of the umbrella header's includes and, newest first,
    of the root CMakeLists' ``# ── Components`` blocks
    (``_libwiring.section_order``). Every writer of those two files sorts by
    it, `apply` included. Before, `apply`'s order was whatever the replay
    left and the adders inserted by history -- a block at the top, an
    include at the bottom -- so ``jm object q && jm object o`` in a split
    layout (whose fragments load sorted) wrote what `apply` then rewrote,
    and so did a standalone object added after a module object.

    "Manifest order" is :func:`load`'s: the central manifest's sections,
    then each ``include`` glob's fragments sorted by path. It is a fact
    about the saved manifest, so a writer asks it AFTER saving the entry it
    is placing.

    >>> object_order({
    ...     "project": {}, "b": {}, "x": {}, "a": {},
    ...     "module": {"m": {"objects": ["x"]}},
    ... })
    ['b', 'a', 'x']
    """
    mods = modules(cfg)
    owned = {o for m in mods for o in module_objects(cfg, m)}
    return [c for c in components(cfg) if c not in owned] + [
        o
        for m in mods
        if not is_no_generate_module(cfg, m)
        for o in module_objects(cfg, m)
    ]


def resolve_module(
    cfg: dict, component: str, declared: str | None = None
) -> str | None:
    """Which module a mutating verb should regenerate for *component*.

    *declared* is the command's ``--module``. When it is absent this falls back
    to :func:`component_module`, so the flag is a confirmation rather than the
    only way jm can know — which it never was: the manifest records the owner,
    and an object belongs to at most one module.

    **This exists because five verbs treated the flag as the only source of
    truth and silently did the wrong thing without it** (gh-963). `jm method
    gain scale` on a module-owned `gain` took the *standalone* path: it wrote
    the C stub and the benchmark, never touched the module's binding fragment,
    printed ``Done!``, and left a project that compiles and imports with no
    `.scale()` on the class. The only signal was `jm status` reporting drift,
    which nothing prompted the user to run.

    `jm regenerate` already resolved it this way, which is why it was the one
    verb in the family that behaved. One primitive, so the next verb to need
    it cannot get a sixth private answer.

    Returns None for a standalone component — the same value ``--module``'s
    absence carried before, so the standalone paths are unchanged.
    """
    # gh-1310: a template instance is declared by its template. A verb that
    # adds a member to one would have its change folded away by `save` --
    # which refuses it, but only after this verb has already written C. So
    # refuse here, where the member-declaring verbs (method, property, error,
    # warning) first ask about their component, before anything is written.
    _inst = cfg.get(component)
    if isinstance(_inst, dict) and _inst.get(TEMPLATE_ORIGIN_KEY):
        _refuse(
            [
                f"`{component}` is an instance of"
                f" [template.{_inst[TEMPLATE_ORIGIN_KEY]}]: declare the member"
                " on the template, where every instance gets it, or declare"
                " this component outside the template."
            ]
        )
    return declared or component_module(cfg, component)


def scaffold_module(cfg: dict, module: str) -> dict:
    """Add an empty module entry (no objects yet)."""
    cfg.setdefault("module", {})[module] = {"objects": []}
    return cfg


def add_to_module(
    cfg: dict, module: str, object_name: str, before: str = ""
) -> dict:
    """Add *object_name* to an existing module's object list.

    Appended, or -- with *before* (``jm object --before``, gh-2215) --
    inserted ahead of that member. The list is the module's load order
    (gh-1985), which every writer sorts the root CMakeLists and the
    umbrella header by, so placing the entry is all a writer has to do.
    :func:`before_why_not` is the refusal; a caller asks it first.

    >>> cfg = {"module": {"m": {"objects": ["a", "b"]}}}
    >>> add_to_module(cfg, "m", "x", before="b")["module"]["m"]["objects"]
    ['a', 'x', 'b']
    """
    objs = (
        cfg.setdefault("module", {})
        .setdefault(module, {})
        .setdefault("objects", [])
    )
    if before:
        objs.insert(objs.index(before), object_name)
    else:
        objs.append(object_name)
    return cfg


def before_why_not(cfg: dict, module: "str | None", before: str) -> str:
    """Why ``jm object --before <before>`` cannot place an object, or ``""``.

    gh-2215. ``--before`` sets a position in a module's ``objects`` list,
    so it needs a module, and it names a member of that module.

    >>> cfg = {"module": {"m": {"objects": ["a"]}, "n": {"objects": ["b"]}}}
    >>> before_why_not(cfg, "m", "a")
    ''
    >>> before_why_not(cfg, None, "a")[:30]
    '--before a needs --module: it '
    >>> before_why_not(cfg, "m", "b")
    "--before b: 'b' is in module 'n', not 'm'"
    >>> before_why_not(cfg, "m", "zz")
    "--before zz: module 'm' has no object 'zz' (it has: a)"
    """
    if not before:
        return ""
    if not module:
        return (
            f"--before {before} needs --module: it places the object in a "
            "module's load order, and a standalone object has none"
        )
    if before in module_objects(cfg, module):
        return ""
    home = component_module(cfg, before)
    if home:
        return f"--before {before}: '{before}' is in module '{home}', not '{module}'"
    have = ", ".join(module_objects(cfg, module)) or "no objects"
    return (
        f"--before {before}: module '{module}' has no object '{before}' "
        f"(it has: {have})"
    )


def module_of(cfg: dict, obj: str) -> str:
    """The module id owning *obj*, or ``""`` when it is a standalone object.

    The manifest records the relationship one way only — ``[module.X] objects``
    lists its members — so the reverse lookup is a scan. Needed wherever a
    render has the component but not its module, which is how every
    synthesized doctest in a module component's binding came to name
    ``from <pkg> import <Component>`` (gh-1208).
    """
    for m in modules(cfg):
        if obj in module_objects(cfg, m):
            return m
    return ""


def module_functions(cfg: dict, module: str) -> list[dict]:
    """Return the module-level function entries for module as [{"name":..., "doc":...}, ...].

    A ``kind`` module has none (gh-1517). jm generates module-level functions
    on a plain module only; on a handle / capsule / composer module the table
    is refused by `_keys` with that advice, and answering it here as well is
    what keeps every reader -- `apply`'s replay, the stubs, the bench and the
    docs -- from routing the rows through a plain module's scaffold that a kind
    module never has. The rows themselves stay in the manifest: the dumper
    reads the table directly, so the author's declaration is never lost.
    """
    data = cfg.get("module", {}).get(module, {})
    if data.get("kind") in ("handle", "capsule", "composer"):
        return []
    return list(data.get("functions", []))


def add_module_function(cfg: dict, module: str, fn: dict) -> dict:
    """Append a function entry to a module's functions list."""
    (
        cfg.setdefault("module", {})
        .setdefault(module, {})
        .setdefault("functions", [])
        .append(fn)
    )
    return cfg


class ModulePaths(NamedTuple):
    """Derived forms of a (possibly dotted) module id (gh nested modules).

    A module name like ``dsp.filters`` is a *package path*: it nests the
    extension under ``src/<pkg>/dsp/filters/`` and imports as
    ``pkg.dsp.filters``. The single name plays three roles that nesting splits
    apart, so each is derived once here:

    ``id``      The canonical dotted name — the TOML key under ``[module.X]``.
    ``leaf``    Final segment (``filters``) — the ``.so`` basename, ``PyInit_``
                symbol, ``.m_name``, and the ``from .<leaf> import`` line.
    ``cname``   Dots→underscores (``dsp_filters``) — the CMake target, the
                ``native/src/<cname>/`` directory and C file prefixes. A single
                ``\\w+`` token, so the flat native tree and apply/remove
                ``add_subdirectory`` machinery are untouched.
    ``pypath``  Dots→slashes (``dsp/filters``) — the Python output directory
                under ``src/<pkg>/`` and the CMake ``LIBRARY_OUTPUT_DIRECTORY``.
    ``parents`` Intermediate package names (``["dsp"]``) that need a plain
                ``__init__.py`` marker for ``pkg.dsp`` to be importable.

    Invariant: for a *dotless* id, ``leaf == cname == pypath == id`` and
    ``parents == ()`` — every field equals today's string, so flat modules
    render byte-for-byte unchanged.

    >>> ModulePaths.of("dsp.filters")
    ModulePaths(id='dsp.filters', leaf='filters', cname='dsp_filters', pypath='dsp/filters', parents=('dsp',))
    >>> ModulePaths.of("dsp")
    ModulePaths(id='dsp', leaf='dsp', cname='dsp', pypath='dsp', parents=())
    """

    id: str
    leaf: str
    cname: str
    pypath: str
    parents: tuple[str, ...]

    @classmethod
    def of(cls, module_id: str) -> "ModulePaths":
        segs = module_id.split(".")
        return cls(
            id=module_id,
            leaf=segs[-1],
            cname="_".join(segs),
            pypath="/".join(segs),
            parents=tuple(segs[:-1]),
        )


def module_paths(module_id: str) -> ModulePaths:
    """Derived path/identifier forms for a (possibly dotted) module id."""
    return ModulePaths.of(module_id)


def module_fragment(root: Path, module_id: str) -> Path:
    """The split-layout fragment a module's ``[module.X]`` is written to.

    ``modules/<cname>.toml``: a dotted id is spelled by its cname
    (``dsp.filters`` -> ``modules/dsp_filters.toml``), one clean extension
    the ``modules/*.toml`` include glob still reaches; the dotted id lives
    inside the file. The one spelling of that path, for `save` routing a
    new module and `migrate-to-fragments` moving an inline one (gh-2306):
    the two disagreed, so one manifest gave differently named fragments
    depending on how the project got there.

    Examples
    --------
    >>> module_fragment(Path("p"), "dsp.filters").as_posix()
    'p/modules/dsp_filters.toml'
    """
    return root / "modules" / f"{module_paths(module_id).cname}.toml"


def module_cnames(cfg: dict) -> set[str]:
    """CMake-target / native-dir names (cname) of every module.

    The top ``CMakeLists.txt`` carries ``add_subdirectory(native/src/<cname>)``
    lines; apply classifies those blocks by membership in this set, so it must
    compare against the cname token the regex captures, not the dotted id.
    """
    return {module_paths(m).cname for m in modules(cfg)}


def collocated_object(cfg: dict, module: str) -> str | None:
    """The object of *module* that shares the module's native directory.

    An object's C lives in ``native/src/<obj>/`` and a module's in
    ``native/src/<cname>/``, so the one object named for the module's
    **cname** writes into the module's own directory: its
    ``<obj>_core`` IS the module's core, and its ``CMakeLists.txt``,
    ``test_``/``bench_<obj>_core`` and ``*_extra.cmake`` hook are the
    module's. Every other object is a member with a directory of its own.

    The cname, not the leaf and not the dotted id: for a flat module the
    three are one string, and for ``dsp.filters`` only ``dsp_filters`` names
    the directory. gh-1949: the module CMakeLists asked the leaf, so an
    object ``filters`` was written into ``native/src/filters/`` AND
    prepended to the module's file as collocated -- ``filters_core``
    declared twice, and a project that did not configure -- while ``apply``
    asked the dotted id, which no object name can equal. This is the one
    answer every writer asks.

    Parameters
    ----------
    cfg : dict
        The loaded manifest.
    module : str
        The module id, dotted or flat.

    Returns
    -------
    str or None
        The collocated object's name, or ``None`` when every object of
        *module* has its own directory.

    Examples
    --------
    >>> cfg = {"module": {"dsp.filters": {"objects": ["filters", "fir"]}}}
    >>> collocated_object(cfg, "dsp.filters") is None
    True
    >>> cfg["module"]["dsp.filters"]["objects"].append("dsp_filters")
    >>> collocated_object(cfg, "dsp.filters")
    'dsp_filters'
    >>> collocated_object({"module": {"fft": {"objects": ["fft"]}}}, "fft")
    'fft'
    """
    cname = module_paths(module).cname
    return cname if cname in module_objects(cfg, module) else None


#: The Python test package jm writes in every package directory it fills:
#: ``src/<pkg>/tests/``, and ``<module package>/tests/`` for each module.
PY_TESTS_DIR = "tests"
#: The Python benchmark package beside it (``src/<pkg>/benchmarks/`` ...).
PY_BENCH_DIR = "benchmarks"
#: Every package directory jm writes below a package directory it fills,
#: whatever the manifest declares. The writers (`_new`, `_init`,
#: :func:`python_bench_file`) read these names, and
#: :func:`namespace_errors` reserves them (gh-2854): a component or module
#: there is hidden by jm's own package.
PACKAGE_DIRS = (PY_TESTS_DIR, PY_BENCH_DIR)


def module_package_dirs(cfg: dict) -> "frozenset[str]":
    """Every package directory below ``src/<pkg>/`` the manifest's modules
    fill (:func:`module_package_resolved`), with each of its parents."""
    out: "set[str]" = set()
    for m in modules(cfg):
        parts = [p for p in module_package_resolved(cfg, m).split("/") if p]
        out |= {"/".join(parts[: i + 1]) for i in range(len(parts))}
    return frozenset(out)


def reserved_package_dirs(cfg: dict) -> "frozenset[str]":
    """jm's own packages below ``src/<pkg>/`` for *cfg* (gh-2854): every
    :data:`PACKAGE_DIRS` name at the package root and inside each module's
    package directory. :func:`namespace_errors` refuses a component or
    module there, and the completeness gates hold every directory jm writes
    to being a component's, a module's, or one of these."""
    packages = {module_package_resolved(cfg, m) for m in modules(cfg)} - {""}
    return frozenset(
        f"{base}{d}"
        for base in ["", *(f"{p}/" for p in packages)]
        for d in PACKAGE_DIRS
    )


def member_table_errors(cfg: dict) -> "list[str]":
    """Every ``[module.X] objects`` entry that names no component (gh-2927).

    A module's objects are components: each has its own table, ``[<obj>]``,
    which `jm object --module` writes beside the entry. An entry naming no
    table referred to nothing, and every reader went on as if it were a
    declaration -- `apply` built a default object under the name, with a
    core, a binding fragment, a stub and tests, and said nothing; a
    misspelt ``biqaud`` built a ghost and left the real ``biquad`` out of
    the module. A name that refers to nothing is refused (gh-1914's rule),
    by `load` and by `save` alike, naming the entry, the table it lacks,
    and the command that adds one.

    >>> member_table_errors({"module": {"m": {"objects": ["fir"]}},
    ...                      "fir": {}})
    []
    >>> print(member_table_errors(
    ...     {"module": {"m": {"objects": ["fir", "biqaud"]}},
    ...      "fir": {}, "biquad": {}})[0])
    [module.m] objects names 'biqaud', which has no [biqaud] table, so it \
declares nothing: did you mean 'biquad'? Add an object with `jm object \
biqaud --module m`, or correct the entry.
    """
    import difflib

    have = set(components(cfg))
    out: "list[str]" = []
    for mod in modules(cfg):
        for obj in module_objects(cfg, mod):
            if obj in have:
                continue
            near = difflib.get_close_matches(str(obj), sorted(have), n=1)
            hint = f" did you mean '{near[0]}'?" if near else ""
            out.append(
                f"[module.{mod}] objects names '{obj}', which has no"
                f" [{obj}] table, so it declares nothing:{hint} Add an"
                f" object with `jm object {obj} --module {mod}`, or correct"
                " the entry."
            )
    return out


def namespace_errors(cfg: dict) -> "list[str]":
    """Every C symbol stem two owners claim in the one native namespace
    (gh-2142).

    A module's **cname** (its id with dots as underscores) and a component's
    name are one namespace: each names a directory below ``native/src/``, a
    CMake target, the C symbol stem and the Python extension module. Two
    owners of one name write into each other's files -- an object named
    for a module's cname was scaffolded into that module's directory,
    exited 0, and left a project ``status --check`` called STALE and whose
    import failed. The one exception is the collocated object
    (:func:`collocated_object`, gh-1949): the object of module X named for
    X's own cname, which IS the module's core by design.

    Owners are compared by their C symbol stem, :func:`_csym.stem` -- the
    one definition, not a copy of its ``<prefix>_`` rule. Without
    ``[project] c_prefix`` the stem is the name, so this is the name
    comparison; with one, two different names can derive one stem
    (``filt`` and ``p_filt`` under prefix ``p`` both derive
    ``p_filt_create`` and ``P_FILT_CORE_H``), which `apply` and `status`
    refused through :func:`_csym.duplicates` but every verb accepted.
    That pairing is refused here for module against module, component
    against module, and component against component, in either order.

    The one rule, asked by `load` and `save` of the whole manifest --
    `jm module` meets it at its `save`, which comes before any file of the
    module -- and by `jm object` of the manifest as it would read with the
    object, since that verb writes files before it saves. A verb that
    introduces a name asks it this way rather than spelling its own copy.
    A manifest `load` has accepted holds no clash, so whatever a verb's
    trial manifest reports is its own.

    Parameters
    ----------
    cfg : dict
        The manifest, or a verb's trial of it.

    Returns
    -------
    list of str
        One sentence per clash, in manifest order, naming both owners and
        the stem they share; empty when none.

    Examples
    --------
    >>> namespace_errors({"module": {"filt": {"objects": ["filt"]}},
    ...                   "filt": {}})
    []
    >>> e = namespace_errors({"module": {"filt": {"objects": []}},
    ...                       "filt": {}})
    >>> e[0].split(":")[0]
    "the standalone component 'filt' and module 'filt' share the C symbol stem 'filt'"
    >>> e = namespace_errors({"module": {"a": {"objects": []},
    ...                                  "b": {"objects": ["a"]}}, "a": {}})
    >>> e[0].split(":")[0]
    "component 'a' of module 'b' and module 'a' share the C symbol stem 'a'"
    >>> e = namespace_errors({"module": {"dsp.f": {}, "dsp_f": {}}})
    >>> e[0].split(":")[0]
    "modules 'dsp.f' and 'dsp_f' share the C symbol stem 'dsp_f'"
    >>> e = namespace_errors({"project": {"name": "p"},
    ...                       "module": {"dsp.f": {"objects": []}},
    ...                       "dsp": {}})
    >>> e[0].split(" --")[0]
    "the standalone component 'dsp' and module 'dsp.f' both claim the Python name 'p.dsp': the module makes it a package, which hides the component's extension"
    >>> e = namespace_errors({"project": {"c_prefix": "p"},
    ...                       "filt": {}, "p_filt": {}})
    >>> e[0].split(":")[0]
    "the standalone components 'filt' and 'p_filt' share the C symbol stem 'p_filt'"
    """
    from . import _csym

    rule = (
        "modules, components, and nested-module cnames share one "
        "namespace (the native/src/ directory, the CMake target, the C "
        "symbol stem), which only a module and its own collocated object "
        "may share -- rename one of them"
    )
    module_at: dict[str, str] = {}
    errors: list[str] = []
    for m in modules(cfg):
        s = _csym.stem(cfg, module_paths(m).cname)
        if s in module_at:
            errors.append(
                f"modules '{module_at[s]}' and '{m}' share the C symbol "
                f"stem '{s}': {rule}"
            )
        else:
            module_at[s] = m
    component_at: dict[str, str] = {}
    for comp in components(cfg):
        s = _csym.stem(cfg, comp)
        home = module_of(cfg, comp)
        m = module_at.get(s)
        if m is not None and not (
            m == home and collocated_object(cfg, home) == comp
        ):
            who = (
                f"component '{comp}' of module '{home}'"
                if home
                else f"the standalone component '{comp}'"
            )
            errors.append(
                f"{who} and module '{m}' share the C symbol stem '{s}': {rule}"
            )
        if s in component_at:
            errors.append(
                f"the {_component_pair(cfg, component_at[s], comp)} "
                f"share the C symbol stem '{s}': {rule}"
            )
        else:
            component_at[s] = comp
    # gh-2854: the Python side of the same namespace. A standalone
    # component imports as `<pkg>.<comp>` (`<pkg>/<comp>.so`); a dotted
    # module, or one with a `package`, makes `<pkg>/<top>/` a package --
    # and the package wins the import, so the component's class is
    # unreachable (`ImportError: cannot import name 'Dsp' from 'p.dsp'`)
    # on a tree `status --check` called clean. A flat module named for the
    # component is the stem clash above, so it is not reported twice.
    pkg = cfg.get("project", {}).get("name", "")
    standalone = {c for c in components(cfg) if not module_of(cfg, c)}
    for m in modules(cfg):
        top = module_package_resolved(cfg, m).split("/")[0]
        if top != m and top in standalone:
            errors.append(
                f"the standalone component '{top}' and module '{m}' both"
                f" claim the Python name '{pkg}.{top}': the module makes"
                f" it a package, which hides the component's extension"
                " -- rename one of them"
            )
    # ...and jm's own packages (`PACKAGE_DIRS`): `src/<pkg>/tests/` and
    # `benchmarks/`, and the same two in every module's package directory.
    # A standalone `tests` (`<pkg>/tests.so`) or a module whose package path
    # passes through one is hidden by, or mixed into, jm's package.
    reserved = reserved_package_dirs(cfg)
    for comp in sorted(standalone & reserved):
        errors.append(
            f"the standalone component '{comp}' takes the name of jm's own"
            f" package '{pkg}.{comp}' (src/{pkg}/{comp}/), which hides its"
            " extension -- rename it"
        )
    for m in modules(cfg):
        parts = module_package_resolved(cfg, m).split("/")
        hit = next(
            (
                "/".join(parts[: i + 1])
                for i in range(len(parts))
                if "/".join(parts[: i + 1]) in reserved
            ),
            None,
        )
        if hit:
            errors.append(
                f"module '{m}' puts its package in jm's own package"
                f" '{pkg}.{hit.replace('/', '.')}' (src/{pkg}/{hit}/)"
                " -- rename it, or give it another `package`"
            )
    # gh-1983: and a module's binding fragments, `<cname>_ext_<id>.c` -- an
    # object's id is its name, a view's its lowercased class name
    # (`view_frag_id`). Two members of one id are rendered into one file,
    # which the aggregator includes twice: a view `Frame` over an object
    # `frame` (renamed `FrameBuilder`) built `unknown type name
    # 'FrameBuilderObject'` on a tree `status --check` called clean.
    for m in modules(cfg):
        cname = module_paths(m).cname
        frag_at = {o: f"object '{o}'" for o in module_objects(cfg, m)}
        for parent, v in module_views(cfg, m):
            fid = view_frag_id(v)
            who = f"view '{v.get('class_name')}' of '{parent}'"
            if fid in frag_at:
                frag = INC.fragment_name(cname, fid)
                errors.append(
                    f"{frag_at[fid]} and {who} in module '{m}' both bind"
                    f" through {frag}, the fragment named for"
                    " the lowercased class name -- rename the view"
                )
            else:
                frag_at[fid] = who
    return errors


def _component_pair(cfg: dict, a: str, b: str) -> str:
    """How :func:`namespace_errors` names two components sharing a stem:
    ``standalone components 'a' and 'b'`` when neither is in a module,
    else each with its module."""

    def one(comp: str) -> str:
        home = module_of(cfg, comp)
        return f"'{comp}' (module '{home}')" if home else f"'{comp}'"

    if not module_of(cfg, a) and not module_of(cfg, b):
        return f"standalone components '{a}' and '{b}'"
    return f"components {one(a)} and {one(b)}"


def valid_identifier(name: str) -> bool:
    """True when *name* can be written into generated C and Python unchanged.

    gh-625: this predicate was written out five separate times — for the
    project, component, object, function, and module-segment names — and
    reachable from none of the commands that were missing it. `jm property`
    and `jm method` accepted any string, wrote it into the **sacred** header,
    the binding, the stub and the manifest, and exited 0; the next `make`
    then failed in generated code the user did not write, and the stub was
    not parseable Python.

    One implementation, so a command added later inherits the check instead
    of being remembered. gh-625 preserved the five copies' semantics
    byte-for-byte, which put their shared mismatch in one place where it
    could be decided; gh-784 decided it, and the two halves got opposite
    answers:

    **Uppercase stays accepted.** A view's class name is legitimately
    CamelCase and comes through this same predicate (`_view.py`), so the
    *message* was the defect, not the code.

    **Non-ASCII is rejected — the ``isascii()`` term.** ``str.isalnum()`` is
    Unicode-aware, so ``café`` and ``Ωmega`` passed a check about letters and
    digits and were then written into the **sacred** header, where GCC accepts
    UTF-8 identifiers as an extension and MSVC's behaviour differs: a name
    that compiles on one toolchain and not another, arriving silently through
    a name rather than through ``[project] platforms``.

    What earned the tightening is that it was reported first. ``jm status``
    has listed every non-ASCII declared name since v0.55.0 (see
    ``non_ascii_names``), so a project had a release to rename before any
    command refused.

    **The reach is wider than the command line, and that is measured, not
    assumed.** ``jm apply`` replays a manifest through these same declaration
    commands, so this term refuses a name *already written* just as firmly as
    a newly typed one: a tree carrying ``café`` stops applying at the version
    that adds it. That is the tightening gh-784 asks for rather than a side
    effect of it — a name only GCC accepts is not made safe by being old —
    but it is why ``non_ascii_names`` outlives this and why ``jm status``
    prints it before its own replay, which would otherwise refuse and take
    the rename list down with it.
    """
    return (
        bool(name)
        and name.isascii()
        and name.replace("_", "").isalnum()
        and not name[0].isdigit()
    )


#: Why a name made only of letters was refused. `café` satisfies every word
#: of the generic message ("letters, digits, and underscores"), so printing
#: that at someone who typed it says nothing they can act on — the rule they
#: broke is one the generic wording does not contain. Shared by the two
#: messages over `valid_identifier` (`validate_name` and `validate_module_id`)
#: because a hint written twice is the peer-implementation shape that has
#: already cost this predicate one whole-defect-left-intact round.
_NON_ASCII_HINT = (
    "Non-ASCII names reach the generated C header, where GCC accepts UTF-8\n"
    "identifiers as an extension and MSVC may not — the name would compile "
    "on\none toolchain and not another. Use ASCII letters, digits, and "
    "underscores."
)


def validate_name(name: str, kind: str) -> str | None:
    """Return the standard error message for an invalid *kind* name, or
    ``None``. *kind* is the noun the user sees: ``"object"``, ``"property"``,
    ``"method"``, ``"function"``, ``"project"``, ``"component"``."""
    if valid_identifier(name):
        # gh-2640: a component is a top-level manifest table, so one named
        # for a reserved section IS that section -- `jm object project`
        # replaced `[project]` with the object's keys and exited 0. It is
        # also what keeps a component's `test_<name>.py` off the project's
        # own `test_project.py` (`_new.SMOKE_TEST`).
        if kind in ("object", "component") and name in NOT_COMPONENTS:
            return (
                f"'{name}' is not a valid {kind} name.\n"
                f"`{name}` is a reserved top-level key of {FILENAME}, and "
                "every component is the table of its own name. Choose "
                "another name."
            )
        return None
    # gh-784: "lowercase" was the false word. `str.isalnum()` is case-blind,
    # and uppercase is load-bearing — a view's class name is legitimately
    # CamelCase and goes through this same predicate (`_view.py`). The message
    # described a stricter rule than the code enforced, and it is the only
    # thing a user ever sees, so the message was what was wrong.
    #
    # The other half went the other way: non-ASCII is now rejected, so
    # "ASCII letters" is the rule the code enforces rather than a hedge.
    if name and not name.isascii():
        return f"'{name}' is not a valid {kind} name.\n{_NON_ASCII_HINT}"
    return (
        f"'{name}' is not a valid {kind} name.\n"
        "Use ASCII letters, digits, and underscores only; "
        "must not start with a digit."
    )


#: Top-level manifest sections the name walk does not enter. ``template`` is
#: covered below. ``app`` is a decision rather than an oversight: ``jm app --name``
#: becomes a filename, a CMake target and a console script's ``prog``, all of
#: which legitimately allow a hyphen (``my-tool``), so it is excluded from the
#: identifier check on purpose (pinned in `tests/test_gh625_name_validation`).
#: Reporting one under a heading that says jm will refuse it would be false —
#: nothing refuses an app name, then or later.
# gh-1310: a `[template.X]` body holds `{slot}` values -- `F32To{Elem}` is not
# an identifier and never reaches C. Its instances, which are what does, are
# ordinary components in the same cfg by the time this walk runs, and are
# checked there with their slots filled.
_NAME_WALK_SKIP = frozenset({"app", "template"})

#: ``*_name`` keys whose value is NOT an identifier, and so must not be held
#: to one. The walk is deliberately inverted around this: **any** key called
#: ``name`` or ending in ``_name`` is treated as an identifier unless it is
#: listed here, so a key added later is covered by default and a new exception
#: has to be argued for. Failing open is what gh-910 was.
#:
#: ``capsule_name`` is measured, not assumed: doppler declares
#: ``capsule_name = "doppler.wfm.compose_state"``, a dotted PyCapsule string
#: that reaches C as a string *literal* passed to ``PyCapsule_GetPointer``,
#: never as a symbol. Every other ``*_name`` in that manifest
#: (``class_name``, ``type_name``, ``composer_type_name``, ``record_name``) is
#: a plain CamelCase identifier that becomes a Python type.
_NOT_IDENT_NAME_KEYS = frozenset({"capsule_name"})

#: List-valued keys whose elements jm splices into generated code as
#: identifiers. gh-911, and the reason it is a set rather than a rule: the
#: ``*_name`` half above can be fail-closed because that key shape is reserved
#: for names, and a list of strings is not. Measured across every manifest
#: available, the same shape also carries CMake generator expressions
#: (``extra_link_libs = ["$<TARGET_OBJECTS:stream_core_obj>", "Threads::Threads"]``),
#: an argv (``py_format_command``), file paths (``status_allow``), arbitrary
#: enum choice strings (``values``), numeric literals (``to_json_trailing``),
#: a fixed vocabulary (``platforms``, ``loop``) and **C types**
#: (``multi_output``, validated against ``_CTYPE_META`` at the CLI — gh-911 was
#: filed claiming this one declared names, and it does not; its outputs are
#: positional ``out1``/``out2``).
#:
#: So this half fails OPEN, deliberately and unlike its neighbour: a list key
#: added later is unchecked until it is named here, because the alternative
#: refuses manifests that are correct today. The classification below is
#: measured, not guessed — every element of all 43 occurrences in doppler's
#: manifest is a valid identifier.
#:
#: "Declared" is the wrong test for these and was the wrong word in gh-911.
#: Most are *references* — ``objects``, ``depends_on``, ``c_deps``,
#: ``exclude_methods`` name something declared elsewhere or hand-written in
#: C. They belong here anyway: jm writes each one into generated C or Python
#: verbatim (a ``PyType_Ready(&<extra_type>Type)``, a CMake target, an
#: ``__init__.py`` import), so a malformed one breaks the generated file
#: whether or not this manifest is where it was born. ``composes`` is checked
#: too, though jm writes it nowhere (gh-1914: an unread key).
_NAME_LIST_KEYS = frozenset(
    {
        "aliases",
        "extra_types",
        "objects",
        "depends_on",
        "composes",
        "c_deps",
        "exclude_methods",
        "factories",
    }
)

#: Tables where EVERY list of strings is names, whatever the key. A
#: ``[module.<m>.reexports]`` table is keyed by the *source module*
#: (``wfm_writer = ["Writer", "write_blue_header"]``), so its keys are chosen
#: by the project and cannot be enumerated here — the table is the only stable
#: thing about it. Each element becomes a name in the generated `__init__.py`.
_NAME_LIST_TABLES = frozenset({"reexports"})

#: The noun a user reads for a name found under table ``<key>``. Cosmetic
#: ONLY — coverage comes from the walk, so a table missing from this map is
#: still reported, just under the fallback noun. That split is the point: the
#: thing that goes stale (prose) cannot take the thing that must not (the set
#: of names checked) down with it.
_KIND_LABELS = {
    "state": "state field",
    "aliases": "alias",
    "extra_types": "extra type",
    "objects": "object",
    "composes": "composed module",
    "c_deps": "C dependency",
    "exclude_methods": "excluded method",
    "init_params": "init param",
    "array_args": "array arg",
    "create_args": "create arg",
    "result_fields": "result field",
    "properties": "property",
    "factories": "factory",
    "depends_on": "dependency",
    "enum": "enum",
    "destroy": "destroy method",
    "project": "project",
}


def _kind_label(table_key: str, name_key: str) -> str:
    """The noun for a name found at ``<table_key>.<name_key>``.

    Falls back to the table key with one trailing ``s`` dropped, which is
    right for every regular plural jm has (``methods`` -> ``method``,
    ``getters`` -> ``getter``, ``serializers`` -> ``serializer``) and is only
    ever cosmetic when it is not.
    """
    if name_key != "name":
        # `class_name` under `views` is a view's Python class; the same key on
        # an object is that object's own `--class-name` override. Same word,
        # two declarations, and the report should not call both "view class".
        if name_key == "class_name":
            return "view class" if table_key == "views" else "class name"
        return name_key.replace("_", " ")
    if table_key in _KIND_LABELS:
        return _KIND_LABELS[table_key]
    label = table_key[:-1] if table_key.endswith("s") else table_key
    return label.replace("_", " ")


def _is_name_key(key: str) -> bool:
    """True when *key* holds a name that must be a valid identifier."""
    return (
        key == "name" or key.endswith("_name")
    ) and key not in _NOT_IDENT_NAME_KEYS


def _is_name_list(key: str, table_key: str, value: "object") -> bool:
    """True when *value* is a list whose elements are names (gh-911).

    Recognised by the key, or by the enclosing table for ``reexports`` — whose
    keys are source-module names the project chooses. Only lists that are
    entirely strings qualify: the same key can carry tables elsewhere
    (``depends_on`` and ``factories`` both appear in both shapes), and those
    are walked as tables so their ``name`` key is found the ordinary way.
    """
    if not isinstance(value, list) or not value:
        return False
    if not all(isinstance(element, str) for element in value):
        return False
    return key in _NAME_LIST_KEYS or table_key in _NAME_LIST_TABLES


def declared_names(cfg: dict) -> "list[tuple[str, str, str]]":
    """``[(kind, name, where), ...]`` for every name a manifest declares.

    Derived from the manifest rather than enumerated, because enumerating it
    is what gh-910 is. Three separate hand-written passes each listed the
    declaration kinds they could think of, and each missed some — the last one
    missing `array_args`, every method `param`, a custom `destroy` name, and
    the entire handle/composer/capsule surface (`create_args`, `getters.
    fields`, `methods.args`, `factories`, `serializers`). A check that can only
    stay correct by being remembered is the shape this repo has decided does
    not work.

    Two things are structural rather than declared in a ``name`` key, and are
    the only special cases: an **object** is a top-level table whose *key* is
    the name, and a **module** is a key under ``[module]``. Everything else —
    including ``[project] name`` — is found by the walk.

    **Lists of names are covered too, by an allow-list (gh-911).** A handful
    of keys hold names as a plain list of strings rather than as tables with a
    ``name`` key — ``aliases``, ``extra_types``, ``objects``, the
    ``[<module>.reexports]`` table. Those cannot use the fail-closed rule the
    ``*_name`` keys get, because a list of strings is not a shape reserved for
    names: it also carries CMake generator expressions, an argv, file paths,
    enum choice strings and C types. See ``_NAME_LIST_KEYS`` for the
    classification and why this half fails open where the other half does not.

    ``where`` is the dotted manifest path (``w.state[0].name``), so an error
    can point at the declaration instead of leaving the author to find which
    of eleven methods carries the bad param.

    Returns
    -------
    list of (str, str, str)
        ``(kind, name, where)``. ``kind`` is the noun a user reads; see
        :func:`_kind_label`.
    """
    found: list[tuple[str, str, str]] = []

    def _walk(node: object, trail: list[str], table_key: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if (
                    isinstance(value, str)
                    and _is_name_key(key)
                    # gh-2955: a link row's `name` is a CMake link item.
                    and table_key != "extra_link_libs"
                ):
                    found.append(
                        (
                            _kind_label(table_key, key),
                            value,
                            ".".join(trail + [key]),
                        )
                    )
                elif _is_name_list(key, table_key, value):
                    label = (
                        "re-export"
                        if table_key in _NAME_LIST_TABLES
                        else _kind_label(key, "name")
                    )
                    for index, element in enumerate(value):
                        found.append(
                            (
                                label,
                                element,
                                ".".join(trail + [f"{key}[{index}]"]),
                            )
                        )
                else:
                    _walk(value, trail + [key], key)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                _walk(value, trail[:-1] + [f"{trail[-1]}[{index}]"], table_key)

    # A `_`-prefixed key is runtime state that `load` or a command attaches
    # (`_doc_blocks`, `_group`), not something the manifest declares, and
    # `_strip_private` is where that is already decided. `_doc_blocks` maps a
    # documented C struct member to its Doxygen text, so a member called
    # `name` -- very common -- reads as `{"name": "e.g. ..."}` and the walk
    # took the prose for a declared name (gh-1932).
    cfg = _strip_private(cfg)
    comps = set(components(cfg))
    for key, value in cfg.items():
        if key in _NAME_WALK_SKIP:
            continue
        if key in comps:
            found.append(("object", key, key))
        elif key == "module":
            for module_id in value if isinstance(value, dict) else ():
                found.append(("module", module_id, f"module.{module_id}"))
        _walk(value, [key], key)
    return found


def non_ascii_names(cfg: dict) -> "list[tuple[str, str]]":
    """``[(kind, name), ...]`` for every declared name outside ASCII.

    The half of gh-784 worth actually rejecting, reported a release before it
    was. ``valid_identifier`` accepted them through v0.55.0 — ``str.isalnum()``
    is Unicode-aware, so ``café`` and ``Ωmega`` passed a check whose message
    talked about letters and digits — and a project carrying one **builds**,
    which is why the predicate could not simply be tightened on the spot.

    **This report outlives the tightening, and matters more after it.** The
    ``isascii()`` term does not stop only new declarations: ``apply`` replays
    the manifest through the same commands, so a tree already carrying
    ``café`` is refused outright. Its author needs the list of names to
    rename, and the refusal hands them one at a time — which is why
    ``_status`` prints this *before* the scratch replay that dies. A report
    reachable only by projects that do not need it is not a migration story.

    Why non-ASCII is the dangerous half, where uppercase is not: GCC accepts
    UTF-8 identifiers as an extension, MSVC's behaviour differs, and the
    ``.pyi`` is fine either way. So a name can compile on one toolchain and not
    another — the portability trap ``[project] platforms`` exists to make
    explicit, arriving silently through a name instead.

    Reporting first is what gave a project a release to rename before `apply`
    started refusing, which is the migration story gh-784 asks for. Nothing
    here rejects anything, then or now.

    **Every declared name, or the promise is worthless.** A staged tightening
    says one thing: rename what this lists and `apply` will not refuse you
    later. Covering some kinds and not others breaks precisely that — the
    project renames what it was shown, ships, and is refused anyway for a name
    it was never told about, having read a partial list as a clean bill of
    health. gh-910 is what that cost: this walk was hand-written three times,
    each pass adding the kinds the last one missed, and the third still missed
    ``array_args``, every method ``param``, a custom ``destroy`` name, and the
    whole handle/composer surface. It is :func:`declared_names` now — derived
    from the manifest, so a declaration kind added later is covered without an
    edit here.

    Returns
    -------
    list of (str, str)
        ``kind`` is the noun a user sees ("object", "method", ...). Empty for
        every project whose names are ASCII, which is effectively all of them.
    """
    # Deduplicated on (kind, name), because one name can legitimately be
    # declared in two places: a module's `objects = [...]` list repeats the
    # component names that are already top-level tables (gh-911 brought that
    # list into the walk). The gate below wants every occurrence and its path;
    # a person reading a rename list wants each name once.
    seen: set[tuple[str, str]] = set()
    report: list[tuple[str, str]] = []
    for kind, name, _ in declared_names(cfg):
        if name.isascii() or (kind, name) in seen:
            continue
        seen.add((kind, name))
        report.append((kind, name))
    return report


def require_name(name: str, kind: str) -> None:
    """Exit 1 with the standard message when *name* is not a valid
    identifier. The one-line form for a command's argument check."""
    msg = validate_name(name, kind)
    if msg:
        print(f"error: {msg}", file=_sys.stderr)
        _sys.exit(1)


def as_named_tables(entries: "object") -> "list[dict]":
    """Normalise a declaration payload to the manifest's own table shape.

    A command's ``params`` / ``state_vars`` / ``init_params`` argument is a
    list of positional tuples when it came from the CLI and a list of dicts
    when it came from `apply` replaying the manifest. Callers of
    :func:`require_declared_names` need the dict form, and writing
    ``p["name"] if isinstance(p, dict) else p[0]`` at each of them is three
    copies of one decision — the shape that has cost this module a defect
    every time. The first cut did exactly that and raised ``KeyError: 0``
    through every replay in the suite.

    Only the name is read, so the tuple's remaining slots are dropped rather
    than guessed at: they differ per payload (``(name, type)`` vs
    ``(name, type, default)``) and nothing here needs them.
    """
    return [
        entry if isinstance(entry, dict) else {"name": entry[0]}
        for entry in (entries or ())
    ]


def require_declared_names(cfg: dict) -> None:
    """Exit 1 when any name *cfg* declares is not a valid identifier.

    The gate behind :func:`save`, and therefore the one thing here that cannot
    be forgotten. gh-625 made the predicate one implementation and left it
    reachable from six commands; gh-910 was the other half of that — six of
    the eight kinds `non_ascii_names` reported were enforced, two were not, and
    the walk that decided "eight" had itself missed a dozen more.

    Both halves are answered by putting the check where **every** manifest
    write already goes. A command added later inherits it without calling
    anything, a declaration kind added later inherits it without an edit to
    :func:`declared_names`, and a section authored by hand in TOML is checked
    on the `apply` that materialises it rather than by the C compiler three
    files downstream.

    Commands keep their own :func:`require_name` calls. Those are not made
    redundant by this: they fire on the flag the user typed, before anything
    is written, and say ``object name`` rather than pointing at a manifest
    path. This is the backstop, and it reports ``where`` because by the time
    it fires the offending declaration is one of hundreds.
    """
    for kind, name, where in declared_names(cfg):
        # A module id is the one declared name that is legitimately NOT an
        # identifier: `dsp.filters` nests the module in a subpackage, and each
        # dot-separated segment is validated instead. Its own predicate exists
        # for exactly this, so the gate dispatches rather than re-deciding —
        # the first cut sent it through `validate_name` and refused every
        # nested module in the suite.
        msg = (
            validate_module_id(name)
            if kind == "module"
            else validate_name(name, kind)
        )
        if msg:
            print(
                f"error: {msg}\nDeclared at {where} in {FILENAME}.",
                file=_sys.stderr,
            )
            _sys.exit(1)


def validate_module_id(module_id: str) -> str | None:
    """Return an error message for an invalid module id, else ``None``.

    Each dot-separated segment must be a valid identifier (letters/digits/
    underscores, not starting with a digit). Empty, leading/trailing-dot, and
    double-dot names are rejected.

    gh-784: this message is the peer of ``validate_name``'s and said the same
    false word. Both describe one predicate — ``valid_identifier``, which
    accepts ``Foo`` — so fixing one and leaving this one left the defect whole
    for anyone who tripped it on a module id instead of an object name.
    """
    if not module_id:
        return "module name must not be empty"
    segs = module_id.split(".")
    for seg in segs:
        if not valid_identifier(seg):
            head = f"'{module_id}' is not a valid module name.\n"
            if not seg.isascii():
                return head + _NON_ASCII_HINT
            return (
                head + "Use ASCII letters, digits, and underscores only; "
                "dotted names (e.g. dsp.filters) nest the module in a "
                "subpackage. Each dot-separated segment must not start "
                "with a digit."
            )
    return None


def validate_module_package(package: str) -> str | None:
    """Return why *package* is not a ``[module.X] package`` value, else None.

    The value is a DIRECTORY below ``src/<pkg>/``, not a dotted name: every
    reader that writes a file joins it onto that directory as written
    (``root / "src" / pkg / package``), and the import-path readers split
    it on ``/`` (`_docstring.class_import_path`, `_invariants`,
    `_procglobal`). So it is one or more ``/``-separated segments, each a
    :func:`valid_identifier` -- the predicate a module id's segments go
    through -- or ``"."``, the package itself (the `composites` example's
    ``ring``). Anything else was written as given (gh-2064): ``../evil``
    created ``src/evil/``, outside the package, and ``a b``, ``1x``,
    ``Other-Pkg`` and ``a.b`` created directories Python cannot import. The
    message names the value and the rule; each caller says where it came
    from.

    Examples
    --------
    >>> validate_module_package("io") is None
    True
    >>> validate_module_package("dsp/io") is None
    True
    >>> validate_module_package(".") is None
    True
    >>> print(validate_module_package("../evil"))
    "../evil" is not a directory below src/<pkg>/: each "/"-separated segment must be an ASCII identifier (letters, digits and underscores, not starting with a digit), as in "io" or "dsp/io", or the whole value "." for the package itself.
    >>> print(validate_module_package("a.b"))
    "a.b" is not a directory below src/<pkg>/: each "/"-separated segment must be an ASCII identifier (letters, digits and underscores, not starting with a digit), as in "io" or "dsp/io", or the whole value "." for the package itself. A "." does not nest one package in another here; write "a/b".
    """
    if package == "." or all(map(valid_identifier, package.split("/"))):
        return None
    msg = (
        f'"{package}" is not a directory below src/<pkg>/: each'
        ' "/"-separated segment must be an ASCII identifier (letters, digits'
        " and underscores, not starting with a digit), as in"
        ' "io" or "dsp/io", or the whole value "." for the package itself.'
    )
    nested = package.replace(".", "/")
    if nested != package and validate_module_package(nested) is None:
        msg += (
            ' A "." does not nest one package in another here;'
            f' write "{nested}".'
        )
    return msg


def object_ref_edges(cfg: dict, component: str) -> "list[str]":
    """The components *component*'s ``object`` init-params name, in order.

    An edge per reference on the object's own ``init_params`` and on each
    of its views' (gh-504: a view's init-params may name a producer too).
    A reference names ``<comp>`` or ``<comp>.<Class>``; the component is
    the part before the dot. Shared by :func:`object_ref_cycles` and
    ``jm script``, which creates every producer before its consumers.

    >>> cfg = {"a": {"init_params": [{"name": "x", "object": "b.B"}]},
    ...        "b": {}}
    >>> object_ref_edges(cfg, "a")
    ['b']
    """
    sec = cfg.get(component)
    if not isinstance(sec, dict):
        return []
    rows = [
        *(sec.get("init_params") or []),
        *(
            p
            for v in (sec.get("views") or [])
            if isinstance(v, dict)
            for p in (v.get("init_params") or [])
        ),
    ]
    out: list[str] = []
    for p in rows:
        if not isinstance(p, dict):
            continue
        target = str(p.get("object") or "").partition(".")[0]
        if target and target not in out:
            out.append(target)
    return out


#: Why a name twice in one C declaration is refused (gh-2112).
_TWICE_WHY = (
    "each name is one C member or parameter, so the scaffold would not"
    " compile."
)

#: Why a name twice in a record declaration's fields is refused (gh-2805).
#: The columns become the record's numpy dtype, not a C declaration: the
#: scaffold compiles, and numpy refuses the dtype on the first call.
RECORD_TWICE_WHY = (
    "each name is one column of the record's numpy dtype, which refuses a"
    " name twice on the first call that builds it."
)


#: Why a method name twice on one type is refused (gh-2838). Both rows
#: compile, into two `PyMethodDef` entries under one key.
_SHADOWED_WHY = (
    "each name is one method of the type, so the second row is unreachable."
)


def duplicate_row_errors(
    where: str, rows, why: str = _TWICE_WHY
) -> "list[str]":
    """Each name in *rows* declared more than once, as a refusal (gh-2112).

    *rows* is one list that becomes one C declaration (see
    :func:`duplicate_name_errors`), as manifest rows: dicts with a
    ``name``. Asked of a verb's own new rows too, before it renders, where
    there is no manifest to put them in yet. *why* is what the repeat
    breaks: a C declaration by default, :data:`RECORD_TWICE_WHY` for a
    record's columns.

    >>> duplicate_row_errors("'o' state", [{"name": "g"}, {"name": "g"}])[0][:31]
    "'o' state: 'g' is declared twic"
    >>> duplicate_row_errors("'o' state", [{"name": "g"}, {"name": "h"}])
    []
    """
    seen: "set[str]" = set()
    twice: "list[str]" = []
    for row in rows or []:
        name = row.get("name") if isinstance(row, dict) else None
        if not isinstance(name, str):
            continue
        if name in seen and name not in twice:
            twice.append(name)
        seen.add(name)
    return [f"{where}: '{n}' is declared twice; {why}" for n in twice]


def duplicate_name_errors(cfg: dict) -> "list[str]":
    """Every name declared twice in one C struct or parameter list.

    gh-2112. Each of these lists becomes ONE C declaration -- the state
    struct, ``create()``'s parameters, a method's or function's parameters,
    a record's fields -- so a name in it twice is a duplicate member or a
    redefined parameter, and the tree jm wrote does not compile. jm accepted
    every one: ``jm new``/``jm object`` with ``--state g:double:1 --state
    g:double:2`` (or two ``--init-param n``), ``jm method``/``jm function``
    with ``--param a:int --param a:int``, and the same rows by hand. Only
    ``jm add`` refused, for its own new state names.

    A record declaration's ``fields`` (``[[<obj>.records]]``, gh-1405) are
    walked too (gh-2805). They are not a C declaration -- the author's
    struct is -- but the columns of the numpy dtype jm builds from it, so
    a repeat compiled and raised ``ValueError: name already used as a name
    or title`` on the first call of every member speaking the record.

    Asked by `load` and `save`, so a hand-written manifest is refused by
    every command that reads it, and a verb declaring the second name is
    refused before it saves; the mutating-command undo (gh-1867) puts back
    anything it had written. A state field and an init param sharing a name
    is not a duplicate: that is how an init param sets its field.

    >>> duplicate_name_errors({"o": {"state": [
    ...     {"name": "g", "type": "double"},
    ...     {"name": "g", "type": "double"}]}})
    ["'o' state: 'g' is declared twice; each name is one C member or \
parameter, so the scaffold would not compile."]
    >>> duplicate_name_errors({"o": {"state": [{"name": "n"}],
    ...     "init_params": [{"name": "n"}]}})
    []
    """

    rows_of = duplicate_row_errors
    out: "list[str]" = []
    for comp in components(cfg):
        sec = cfg[comp]  # gh-2974: tables only
        out += rows_of(f"'{comp}' state", sec.get("state"))
        out += rows_of(f"'{comp}' init_params", sec.get("init_params"))
        # gh-2805: a record declaration (gh-1405) names its columns once for
        # every member that speaks it, so a repeat reaches each of them.
        for rec in records(cfg, comp):
            if isinstance(rec, dict):
                what = f"'{comp}' record '{rec.get('name')}' fields"
                out += rows_of(what, rec.get("fields"), RECORD_TWICE_WHY)
        owners = [(f"'{comp}'", sec)]
        # A view (gh-504) has its own constructor and its own methods, each
        # one C declaration too; its state is the parent's struct.
        for v in sec.get("views") or []:
            if isinstance(v, dict):
                who = f"'{comp}' view '{v.get('class_name')}'"
                out += rows_of(f"{who} init_params", v.get("init_params"))
                owners.append((who, v))
        for who, owner in owners:
            for m in owner.get("methods") or []:
                if not isinstance(m, dict):
                    continue
                what = f"{who} method '{m.get('name')}'"
                out += rows_of(f"{what} params", m.get("params"))
                out += rows_of(f"{what} result_fields", m.get("result_fields"))
    for mod in modules(cfg):
        for fn in module_functions(cfg, mod):
            what = f"module '{mod}' function '{fn.get('name')}'"
            out += rows_of(f"{what} params", fn.get("params"))
            out += rows_of(f"{what} result_fields", fn.get("result_fields"))
        out += _kind_duplicate_errors(cfg, mod)
    return out


def _nameless_row_errors(where: str, rows) -> "list[str]":
    """Each argument row of a kind module with no ``name`` (gh-3003), which
    left `apply` as a bare ``KeyError: 'name'``. It has none to be reported
    by, so it is given by its place in the list.

    >>> _nameless_row_errors("handle module 'h' create_args",
    ...                      [{"name": "a"}, {"type": "int"}])
    ["handle module 'h' create_args row 2: no `name`, which its C argument \
and its Python keyword are called."]
    """
    return [
        f"{where} row {i}: no `name`, which its C argument and its Python"
        " keyword are called."
        for i, row in enumerate(rows or [], 1)
        if isinstance(row, dict) and not row.get("name")
    ]


def _kind_duplicate_errors(cfg: dict, mod: str) -> "list[str]":
    """:func:`duplicate_name_errors` for a handle, capsule or composer.

    gh-2800. These kinds render their own C, and each list here is one
    declaration in it: a handle's ``create_args`` (its ``tp_init``), a
    method's ``args``, a factory's ``init_params``; a capsule's
    ``init_params`` (its ``create``); a composer source's and segment's
    ``fields`` (a ``tp_init`` and a struct) and a serializer's ``params``.
    Each *where* starts with the owner the kind's ``arg_scopes`` names
    (gh-1525), which is how ``tests/test_gh2800_kind_module_duplicates.py``
    holds this to every scope a kind declares.

    gh-2804: the kinds' member names too, where each name renders one C
    function, so a repeat is ``redefinition of 'Ring_get_used'``: a
    handle's ``methods`` (``<Type>_<name>``), its ``factories``
    (``<leaf>_<name>``) and its getter fields, every ``getters`` table's
    together, as they share one getset (``<Type>_get_<name>``); a
    capsule's ``methods`` (``_fn_<backing>_<name>``); a composer's
    ``serializers`` (``<Composer>_<name>``), and its source's ``computed``
    properties beside its ``fields``, one getset on the source type
    (``<Source>_get_<name>``).
    ``tests/test_gh2804_kind_member_duplicates.py`` derives its cases from
    the rendered C.

    >>> _kind_duplicate_errors({"module": {"h": {"kind": "handle",
    ...     "create_args": [{"name": "n"}, {"name": "n"}]}}}, "h")[0][:44]
    "handle module 'h' create_args: 'n' is declar"
    """
    rows_of = duplicate_row_errors

    def args_of(where: str, rows) -> "list[str]":
        return _nameless_row_errors(where, rows) + rows_of(where, rows)

    kind = module_kind(cfg, mod)
    who = f"{kind} module '{mod}'"
    out: "list[str]" = []
    if kind == "capsule":
        sec = cfg.get("module", {}).get(mod, {})
        out += args_of(f"{who} init_params", sec.get("init_params"))
        out += rows_of(f"{who} methods", sec.get("methods"))
        out += rows_of(f"{who} properties", sec.get("properties"))
        # gh-2838: and the functions those lists derive, across both.
        from ._capsule import member_collisions as _capsule_collisions

        out += _capsule_collisions(cfg, mod)
    elif kind == "handle":
        out += args_of(f"{who} create_args", handle_create_args(cfg, mod))
        for m in handle_methods(cfg, mod):
            if isinstance(m, dict):
                what = f"{who} method '{m.get('name')}' args"
                out += args_of(what, m.get("args"))
        for f in handle_factories(cfg, mod):
            if isinstance(f, dict):
                what = f"{who} factory '{f.get('name')}' init_params"
                out += args_of(what, f.get("init_params"))
        out += rows_of(f"{who} methods", handle_methods(cfg, mod))
        out += rows_of(f"{who} factories", handle_factories(cfg, mod))
        props = [
            f
            for g in handle_getters(cfg, mod)
            if isinstance(g, dict)
            for f in g.get("fields") or []
        ]
        out += rows_of(f"{who} getters fields", props)
        # gh-2838: the members those lists derive, over every list at once.
        from ._handle import member_collisions

        out += member_collisions(cfg, mod)
    elif kind == "composer":
        src = composer_source(cfg, mod)
        # One row for both: a computed property is a getset member beside
        # the stored fields, and a field twice is reported once, not twice.
        rows = list(src.get("fields") or []) + list(src.get("computed") or [])
        out += rows_of(f"{who} source fields and computed", rows)
        seg = composer_segment(cfg, mod).get("fields")
        out += rows_of(f"{who} segment fields", seg)
        out += rows_of(f"{who} settings", composer_settings(cfg, mod))
        for s in composer_serializers(cfg, mod):
            if isinstance(s, dict):
                what = f"{who} serializer '{s.get('name')}' params"
                out += rows_of(what, s.get("params"))
        out += rows_of(f"{who} serializers", composer_serializers(cfg, mod))
        # gh-2908: each factory is one `_factory_<name>` and one module row.
        facs = composer_oo(cfg, mod).get("factories") or []
        out += rows_of(f"{who} oo factories", [{"name": f} for f in facs])
        # gh-2838: an extra method is one `PyMethodDef` row on its type, so a
        # name twice on one type leaves the second unreachable.
        from ._composer import _default_extra_type, extra_methods

        home = _default_extra_type(cfg, mod)
        by_type: "dict[str, list]" = {}
        for r in extra_methods(cfg, mod):
            if isinstance(r, dict):
                by_type.setdefault(r.get("type") or home, []).append(r)
        for tp, rows in by_type.items():
            out += rows_of(
                f"{who} type '{tp}' extra_methods", rows, _SHADOWED_WHY
            )
        # gh-2838: and the functions and members every list derives, across
        # them and what the composer writes itself (`_composer.members`).
        from ._composer import member_collisions as _composer_collisions

        out += _composer_collisions(cfg, mod)
    return out


# The C bodies a manifest section may supply inline, each beside the
# `_file` companion that lifts it from a file instead (`_apply._resolve_impl`
# reads both). An object reads all four; a method and a module function read
# only the first.
IMPL_PAIRS = (
    ("impl", "impl_file"),
    ("create_impl", "create_impl_file"),
    ("reset_impl", "reset_impl_file"),
    ("destroy_impl", "destroy_impl_file"),
)


def impl_unwritten_why(entry: dict) -> str:
    """Why jm writes no C body for method *entry*, or ``""`` (gh-1951).

    The shapes whose ``--impl`` / ``impl`` would be read by nothing.

    >>> impl_unwritten_why({"manual_stub": True})
    'jm writes no C body for a manual_stub method'
    >>> impl_unwritten_why({"varargs": True})
    ''
    """
    for key in ("manual_stub", "codec"):
        if is_set(entry, key):
            return f"jm writes no C body for a {key} method"
    return ""


def impl_key_errors(cfg: dict) -> "list[str]":
    """Every C-body declaration `apply` could not honour, as a refusal.

    gh-1906. Two rules, over the MERGED manifest:

    - A body and its ``_file`` companion (:data:`IMPL_PAIRS`) set together
      on one section -- an object, a method of it or of one of its views,
      or a module function. One body or the other, never both.
    - An object with an ``opaque = true`` state field and neither
      ``create_impl`` nor ``create_impl_file``. The generated ``create()``
      assigns no opaque field, and the struct is ``calloc``'d, so the field
      ships NULL and the first call through it dereferences that.

    gh-1951 added a third: a body on a method jm writes no body for
    (:func:`impl_unwritten_why`).

    Both of the first two were asked only of the fragment ``jm apply <path>`` composed, so
    the same fragment already under ``objects/`` applied through a bare
    ``jm apply`` -- and ``jm status --check`` passed it -- while the
    exclusivity half lived on in a second copy in ``_apply._resolve_impl``.
    Asked by ``apply`` -- bare, and of a fragment before it is copied into
    ``objects/`` -- and by ``status``, before any write. Not by `load`: apply's replay builds a scratch manifest
    verb by verb, and an opaque field reaches it one verb before its
    ``create_impl`` body does, so `load` would refuse every opaque object.

    >>> impl_key_errors({"o": {"state": [
    ...     {"name": "p", "type": "float *", "opaque": True}]}})[0][:43]
    "object 'o': opaque state field(s) [p] need "
    >>> impl_key_errors({"o": {"create_impl": "x", "state": [
    ...     {"name": "p", "type": "float *", "opaque": True}]}})
    []
    >>> impl_key_errors({"o": {"methods": [
    ...     {"name": "m", "impl": "x", "impl_file": "f.c::g"}]}})
    ["object 'o' method 'm': `impl` and `impl_file` are mutually exclusive \
-- set one or the other."]
    """

    def both(who: str, sec: dict, pairs) -> "list[str]":
        return [
            f"{who}: `{ik}` and `{fk}` are mutually exclusive"
            " -- set one or the other."
            for ik, fk in pairs
            if sec.get(ik) and sec.get(fk)
        ]

    out: "list[str]" = []
    for comp in components(cfg):
        sec = cfg[comp]  # gh-2974: tables only
        who = f"object '{comp}'"
        out += both(who, sec, IMPL_PAIRS)
        opaque = [
            s.get("name", "?")
            for s in sec.get("state") or []
            if isinstance(s, dict) and _truthy(s.get("opaque"))
        ]
        if opaque and not (
            sec.get("create_impl") or sec.get("create_impl_file")
        ):
            out.append(
                f"{who}: opaque state field(s) [{', '.join(opaque)}] need"
                " `create_impl` or `create_impl_file` to initialize them --"
                " the generated create() assigns no opaque field, so each"
                " would be NULL."
            )
        owners = [(who, sec)] + [
            (f"{who} view '{v.get('class_name')}'", v)
            for v in sec.get("views") or []
            if isinstance(v, dict)
        ]
        for owner, osec in owners:
            for m in osec.get("methods") or []:
                if isinstance(m, dict):
                    what = f"{owner} method '{m.get('name')}'"
                    out += both(what, m, IMPL_PAIRS[:1])
                    why = impl_unwritten_why(m)
                    if why and any(m.get(k) for k in IMPL_PAIRS[0]):
                        out.append(f"{what}: `impl` is unused -- {why}.")
    for mod in modules(cfg):
        for fn in module_functions(cfg, mod):
            if isinstance(fn, dict):
                what = f"module '{mod}' function '{fn.get('name')}'"
                out += both(what, fn, IMPL_PAIRS[:1])
    return out


def object_ref_cycles(cfg: dict) -> "list[str]":
    """Every cycle in the ``object`` init-param graph, as a refusal.

    gh-2215. A consumer built from a producer's capsule keeps the producer
    alive through a strong reference (gh-790's ``_<name>_owner``), and no
    type jm generates takes part in Python's cyclic GC -- none has a
    ``tp_traverse``. So objects whose references form a cycle can never be
    collected: every one of them leaks. A cycle also has no construction
    order, so no script could rebuild it. Each cycle is named in order,
    from the first of its components the manifest lists.

    >>> cfg = {"a": {"init_params": [{"name": "x", "object": "b"}]},
    ...        "b": {"init_params": [{"name": "y", "object": "a"}]}}
    >>> object_ref_cycles(cfg)[0].split(":")[1].split(".")[0].strip()
    'a -> b -> a'
    >>> object_ref_cycles({"a": {}, "b": {}})
    []
    """
    comps = components(cfg)  # gh-2974: tables only
    graph = {
        c: [t for t in object_ref_edges(cfg, c) if t in comps] for c in comps
    }
    seen: "set[frozenset[str]]" = set()
    out: list[str] = []
    done: "set[str]" = set()

    def walk(node: str, path: "list[str]") -> None:
        for nxt in graph[node]:
            if nxt in path:
                cycle = path[path.index(nxt) :]
                key = frozenset(cycle)
                if key not in seen:
                    seen.add(key)
                    out.append(" -> ".join([*cycle, cycle[0]]))
            elif nxt not in done:
                walk(nxt, [*path, nxt])
        done.add(node)

    for c in comps:
        if c not in done:
            walk(c, [c])
    return [
        f"init_param `object` references form a cycle: {cycle}. Each "
        "consumer holds a strong reference to its producer (gh-790's "
        "`_<name>_owner`), and jm's types have no GC traverse, so objects "
        "in a cycle can never be collected -- every one leaks. Break the "
        "cycle: drop one side's `object` init-param and attach that side "
        "after construction, through a method param declared with "
        "`capsule` and `retain = true` (gh-2327)."
        for cycle in out
    ]


def module_package_errors(cfg: dict) -> "list[str]":
    """Every ``[module.X] package`` that is not a directory below the package.

    Refused when the manifest loads, as a misspelt ``platforms`` is
    (gh-1463): every command reads the manifest through `load` before it
    writes, so `apply` and `status` stop on the value instead of writing
    outside ``src/<pkg>/`` or a directory nothing can import. ``""`` is
    "not declared" (:func:`module_package`), so it passes.

    Examples
    --------
    >>> module_package_errors({"module": {"m": {"package": "io"}}})
    []
    >>> module_package_errors({"module": {"m": {"package": 3}}})
    ['[module.m] package = 3 is not a string; write the directory as one, e.g. "io".']
    """
    out: "list[str]" = []
    for mod, data in (cfg.get("module") or {}).items():
        if not isinstance(data, dict) or not data.get("package"):
            continue
        value = data["package"]
        if not isinstance(value, str):
            out.append(
                f"[module.{mod}] package = {value!r} is not a string;"
                ' write the directory as one, e.g. "io".'
            )
        elif (why := validate_module_package(value)) is not None:
            out.append(f"[module.{mod}] package = {why}")
    return out


def _module_key(mod: str) -> str:
    """TOML table key for a module id — quoted when dotted.

    ``[module."dsp.filters"]`` keeps the dotted id a single key; the bare
    ``[module.dsp.filters]`` would parse as nested tables. A quoted key is a
    basic string, so it is written by the one escaper (gh-1886).

    >>> _module_key("dsp.filters"), _module_key("filt")
    ('"dsp.filters"', 'filt')
    """
    return _toml_basic_string(mod) if "." in mod else mod


def is_mutable(cfg: dict, component: str) -> bool:
    """Return True if the component was scaffolded with --mutable."""
    return _truthy(cfg.get(component, {}).get("mutable"))


def is_no_state(cfg: dict, component: str) -> bool:
    """Return True if the component was scaffolded with --no-state."""
    return _truthy(cfg.get(component, {}).get("no_state"))


def is_streamable(cfg: dict, component: str) -> bool:
    """Return True if the component was scaffolded with --streamable.

    A streamable object gets a generated ``stream()`` generator method and
    ``__iter__`` that drive its producer (the ``variable_output`` method if
    one exists, else the built-in ``steps``) block by block.
    """
    return _truthy(cfg.get(component, {}).get("streamable"))


def is_async_stream(cfg: dict, component: str) -> bool:
    """Return True if the component was scaffolded with --async-stream.

    Adds `__aiter__` / `__anext__` to the generated stream iterator (and an
    async `__aiter__` to the object) on top of the synchronous `stream()` /
    `__iter__`.  Implies `streamable`.
    """
    return _truthy(cfg.get(component, {}).get("async_stream"))


def stream_value(raw: object) -> object:
    """A ``stream()`` default without the constant it is held to.

    gh-3172. ``{constant = "DP_BLOCK", value = 65536}`` is the number, which
    Python shows, tied to C's constant by `stream_value_check`.

    >>> stream_value({"constant": "DP_BLOCK", "value": 65536})
    65536
    >>> stream_value("DP_BLOCK")
    'DP_BLOCK'
    """
    from ._borrow import _is_c_identifier

    if not isinstance(raw, dict):
        return raw
    value = raw.get("value")
    if (
        set(raw) != {"constant", "value"}
        or not _is_c_identifier(str(raw["constant"]))
        or isinstance(value, bool)
        or not isinstance(value, (int, float))
    ):
        raise Refusal(
            f"{raw!r} is not {{constant, value}}: a C constant's name and "
            "the number it has"
        )
    return value


def stream_value_check(raw: object) -> str:
    """The C that fails the build when *raw*'s number is not its constant's.

    >>> print(stream_value_check({"constant": "DP_BLOCK", "value": 64}))
    _Static_assert ((DP_BLOCK) == 64,
                    "DP_BLOCK is not 64, the value the manifest gives");
    <BLANKLINE>
    >>> stream_value_check("DP_BLOCK")
    ''
    """
    if not isinstance(raw, dict):
        return ""
    name, value = raw["constant"], raw["value"]
    return (
        f"_Static_assert (({name}) == {value!r},\n"
        f'                "{name} is not {value!r}, the value the manifest '
        'gives");\n'
    )


def stream_block(raw: object, fallback: int) -> "int | str":
    """A ``stream_block_default`` as C spells it: a number, or a name.

    gh-3172. A positive integer, bare or quoted as `save` writes it, or the
    name of a C constant the component's header defines, or both
    (`stream_value`). ``None`` is
    *fallback*. Anything else raises: it was read as the fallback, silently.

    >>> stream_block(None, 1024), stream_block("256", 1024)
    (1024, 256)
    >>> stream_block("DP_BLOCK", 1024)
    'DP_BLOCK'
    >>> stream_block(0, 1024)  # doctest: +IGNORE_EXCEPTION_DETAIL
    Traceback (most recent call last):
    ...
    Refusal: 0 is not a positive integer or the name of a C constant
    """
    from ._borrow import _is_c_identifier

    raw = stream_value(raw)
    if raw is None:
        return fallback
    if not isinstance(raw, bool):
        text = str(raw).strip()
        if text.isdecimal() and int(text) > 0:
            return int(text)
        if isinstance(raw, str) and _is_c_identifier(text):
            return text
    raise Refusal(
        f"{raw!r} is not a positive integer or the name of a C constant"
    )


def stream_block_default(cfg: dict, component: str) -> "int | str":
    """Default block size for the generated ``stream()`` / ``__iter__``.

    This is the producer argument used when the caller passes no explicit
    block (e.g. ``for blk in obj:``): 1024 when unset, else `stream_block`.
    """
    return stream_block(
        cfg.get(component, {}).get("stream_block_default"), 1024
    )


def stream_hooks(cfg: dict, component: str) -> bool:
    """Whether ``stream()`` takes ``count`` and ``on_block`` (gh-3172).

    It does, unless the object says ``stream_hooks = false``.

    >>> stream_hooks({}, "o"), stream_hooks({"o": {"stream_hooks": False}}, "o")
    (True, False)
    """
    return _truthy(cfg.get(component, {}).get("stream_hooks", True))


def stream_flag(cfg: dict, component: str) -> "dict[str, str]":
    """The flag of ``stream()`` that reads through another method, or ``{}``.

    gh-3172. ``stream_flag = {name = "follow", method = "read_follow"}``
    gives ``stream(block, follow=False)``, which drives the object's usual
    producer, and with ``follow=True`` the method named.
    """
    return dict(cfg.get(component, {}).get("stream_flag") or {})


def stream_options(cfg: dict, component: str) -> dict:
    """What *component*'s manifest says about its ``stream()``.

    The keywords of `_context._stream.make_stream_ctx`, for each of its
    callers, so a new one reaches the binding and both stubs together.
    """
    return {
        "streamable": is_streamable(cfg, component),
        "async_stream": is_async_stream(cfg, component),
        "default_block": cfg.get(component, {}).get("stream_block_default"),
        "flag": stream_flag(cfg, component),
        "hooks": stream_hooks(cfg, component),
        "doc": str(cfg.get(component, {}).get("stream_doc") or ""),
    }


def _stream_key_errors(cfg: dict) -> "list[str]":
    """Every ``stream()`` key with a value nothing could generate (gh-3172).

    >>> _stream_key_errors({"o": {"stream_block_default": "BLOCK"}})
    []
    >>> print(_stream_key_errors({"o": {"stream_block_default": "4 k"}})[0])
    [o] stream_block_default: '4 k' is not a positive integer or the name of \
a C constant
    >>> rt = {"realtime": {"block_seconds": -1}}
    >>> print(_stream_key_errors({"module": {"m": {"composer": rt}}})[0])
    [module.m.composer] realtime block_seconds: -1 is not a positive number \
or the name of a C constant
    """
    from ._borrow import _is_c_identifier

    out = []
    tables = [(f"[{c}]", cfg[c]) for c in components(cfg)] + [
        (f"[module.{m}.composer]", composer_stream(cfg, m))
        for m in cfg.get("module") or {}
    ]
    for where, table in tables:
        try:
            stream_block(table.get("stream_block_default"), 1)
        except ValueError as exc:
            out.append(f"{where} stream_block_default: {exc}")
        doc = table.get("stream_doc", "")
        if not isinstance(doc, str):
            out.append(f"{where} stream_doc: {doc!r} is not a text")
        flag = table.get("stream_flag")
        if flag is not None and not (
            isinstance(flag, dict)
            and set(flag) == {"name", "method"}
            and all(isinstance(v, str) for v in flag.values())
            and flag["name"].isidentifier()
            and not _keyword.iskeyword(flag["name"])
            and flag["name"] not in ("self", "block", "count", "on_block")
        ):
            out.append(
                f"{where} stream_flag is {{name, method}}: the keyword "
                "stream() gains, and the method it then reads through"
            )
        rt = table.get("realtime")
        stopped = rt.get("stopped") if isinstance(rt, dict) else None
        if stopped is not None and not (
            isinstance(stopped, str) and _is_c_identifier(stopped)
        ):
            out.append(
                f"{where} realtime stopped: {stopped!r} is not a C function "
                "name"
            )
        secs = rt.get("block_seconds") if isinstance(rt, dict) else None
        try:
            secs = stream_value(secs)
        except ValueError as exc:
            out.append(f"{where} realtime block_seconds: {exc}")
            secs = None
        if secs is not None and not (
            _is_c_identifier(secs)
            if isinstance(secs, str)
            else isinstance(secs, (int, float))
            and not isinstance(secs, bool)
            and 0 < secs < float("inf")
        ):
            out.append(
                f"{where} realtime block_seconds: {secs!r} is not a positive "
                "number or the name of a C constant"
            )
    return out


def stream_flag_errors(cfg: dict) -> "list[str]":
    """Every ``stream_flag`` whose method ``stream()`` could not read through.

    gh-3172. Asked by ``apply`` of the whole manifest, not at load: the
    replay adds an object's methods one at a time.

    >>> read = {"name": "read", "variable_output": True, "return_type": "float"}
    >>> o = {"stream_flag": {"name": "f", "method": "tail"}, "methods": [read]}
    >>> print(stream_flag_errors({"o": o})[0])
    [o] stream_flag names method 'tail', which is not a variable_output \
method returning what 'read' returns
    >>> o["methods"].append({**read, "name": "tail"})
    >>> stream_flag_errors({"o": o})
    []
    """
    out = []
    for comp in components(cfg):
        flag = stream_flag(cfg, comp)
        if not flag:
            continue
        outs = {
            m["name"]: m.get("return_type")
            for m in methods(cfg, comp)
            if _truthy(m.get("variable_output"))
        }
        first = next(iter(outs), None)
        name = flag["method"]
        if name not in outs or outs[name] != outs[first]:
            out.append(
                f"[{comp}] stream_flag names method '{name}', which is not a "
                "variable_output method returning what "
                + (f"'{first}' returns" if first else "stream() reads")
            )
    return out


def is_no_step(cfg: dict, component: str) -> bool:
    """Return True if the component was scaffolded with --no-step."""
    return _truthy(cfg.get(component, {}).get("no_step"))


def is_header_only(cfg: dict, component: str) -> bool:
    """True when the component's C lives entirely in its header (gh-1311).

    A macro template or a family of ``static inline`` functions has no
    ``_core.c`` for jm to scaffold or keep sacred, and an OBJECT library with
    no sources is a hard CMake **configure** error. Such a component declares
    an INTERFACE core library instead — see `_render.object_core_decl` — which
    also keeps it out of ``lib<pkg>.so`` for free, because `_libwiring`'s
    detector asks whether an ``add_library(... OBJECT`` exists.
    """
    return _truthy(cfg.get(component, {}).get("header_only"))


class CoreFamily(NamedTuple):
    """Where a ``header_only`` component's definitions come from (gh-1310).

    ``macro`` is a hand-written macro in ``header`` (under ``native/inc/``)
    that defines every function of one component, ``static inline``, from
    ``args``. The component's own header then carries DECLARATIONS only --
    with their documentation -- followed by the one line
    :attr:`invocation`, so N components that share a macro cannot differ in
    behaviour, only in prose.
    """

    macro: str
    args: "tuple[str, ...]"
    header: str

    @property
    def invocation(self) -> str:
        """The line `apply` writes into the component header.

        Examples
        --------
        >>> CoreFamily("DECLARE_Q", ("q16", "int16_t"), "fam/q.h").invocation
        'DECLARE_Q (q16, int16_t)'
        """
        return f"{self.macro} ({', '.join(self.args)})"


#: The three keys that make a component a member of a macro family. All or
#: none: a macro with no header cannot be included, and a header with no
#: macro has nothing to invoke.
CORE_FAMILY_KEYS = ("core_macro", "core_args", "core_header")

_C_IDENT_RE = _re.compile(r"[A-Za-z_]\w*")


def core_family(cfg: dict, component: str) -> "CoreFamily | None":
    """The component's :class:`CoreFamily`, or None when it declares none.

    Examples
    --------
    >>> core_family({"q": {"header_only": "true", "core_macro": "DECLARE_Q",
    ...     "core_args": ["q", "int16_t"], "core_header": "fam/q.h"}}, "q")
    CoreFamily(macro='DECLARE_Q', args=('q', 'int16_t'), header='fam/q.h')
    >>> core_family({"q": {}}, "q") is None
    True
    """
    sec = cfg.get(component, {})
    if not sec.get("core_macro"):
        return None
    return CoreFamily(
        str(sec["core_macro"]),
        tuple(str(a) for a in sec.get("core_args") or ()),
        str(sec.get("core_header", "")),
    )


def core_family_errors(name: str, sec: dict) -> "list[str]":
    """Why *sec* cannot be a macro-family member; empty when it can.

    Checked at `load` for every component, a template instance included -- a
    template states the keys once in its body, so one wrong key is reported
    once per instance, each naming the instance.

    Examples
    --------
    >>> core_family_errors("q", {"core_macro": "DECLARE_Q"})  # doctest: +ELLIPSIS
    ['`q` sets core_macro but not core_args, core_header: ...', ...]
    >>> core_family_errors("q", {"header_only": "true",
    ...     "core_macro": "DECLARE_Q", "core_args": ["q"],
    ...     "core_header": "fam/q.h"})
    []
    """
    present = [k for k in CORE_FAMILY_KEYS if k in sec]
    if not present:
        return []
    errors: list[str] = []
    missing = [k for k in CORE_FAMILY_KEYS if k not in sec]
    if missing:
        errors.append(
            f"`{name}` sets {', '.join(present)} but not {', '.join(missing)}:"
            " a macro family needs all three -- the macro, its arguments, and"
            f" the header under {INC.INC_DIR}/ that defines it."
        )
    if not _truthy(sec.get("header_only")):
        errors.append(
            f'`{name}` sets {present[0]} without `header_only = "true"`: the'
            " macro defines the component's functions `static inline`, so"
            " there is no `_core.c` for them to live in."
        )
    if "core_macro" in sec and not _C_IDENT_RE.fullmatch(
        str(sec["core_macro"])
    ):
        errors.append(
            f"`{name}`: core_macro `{sec['core_macro']}` is not a C identifier"
        )
    args = sec.get("core_args")
    if "core_args" in sec and not (
        isinstance(args, list)
        and args
        and all(isinstance(a, str) and a.strip() for a in args)
    ):
        errors.append(
            f"`{name}`: core_args must be a non-empty list of strings, one per"
            " macro argument"
        )
    return errors


def is_opaque_state(cfg: dict, component: str) -> bool:
    """True if the state struct is forward-declared in the header (gh-588).

    An object's ``<comp>_state_t`` is otherwise always a *complete* type in the
    public header, so adopting the object kind for a resource-ish component
    means exporting every member as API — a `FILE *`, a scratch buffer, a
    decoded-keyword array. ``opaque_state`` emits
    ``typedef struct <comp>_state <comp>_state_t;`` instead and leaves the
    definition to hand-written ``_core.c``, which is what the handle kind gives
    you for nothing (#525 finding 8).

    Not to be confused with `opaque_fields`, which declares individual members
    of a *published* struct that jm does not manage.
    """
    return _truthy(cfg.get(component, {}).get("opaque_state"))


def is_no_reset(cfg: dict, component: str) -> bool:
    """Return True if the component was scaffolded with --no-reset.

    gh-542: some objects have nothing coherent to reset — a writer whose
    samples are already on disk and whose written-sample count drives the
    header patch applied at close would be *corrupted* by a reset, not
    returned to a clean state. The honest answer there is "construct a new
    one", and the only way to say that without degrading silently (a C no-op
    returns None, so the caller believes it worked) is to not ship the method
    at all. Symmetric with `is_no_step` / `is_no_state`.
    """
    return _truthy(cfg.get(component, {}).get("no_reset"))


def is_no_python_bench(cfg: dict, component: str) -> bool:
    """Return True if *component* declares ``no_python_bench = true``.

    gh-2316. An object may decline its Python benchmark -- a project whose
    Python rows only re-measured the C kernel plus the binding's call cost
    keeps the C bench and drops ``bench_<obj>.py``. Manifest-only, like
    ``process_global``: `jm apply` replays it, so the replay renders no
    file, `status` stops reporting one MISSING and `apply` stops
    re-scaffolding it. The C ``bench_<obj>_core.c`` is unaffected; a
    method's ``bench = false`` is the knob for that. A file still on disk
    under the key is :func:`declined_python_benches`'s to report.
    """
    return _truthy(cfg.get(component, {}).get("no_python_bench"))


def python_bench_file(
    root: Path, cfg: dict, component: str, module: "str | None" = None
) -> Path:
    """Where *component*'s Python benchmark ``bench_<comp>.py`` lives.

    The one spelling of the path, for `jm remove` and gh-2316's report: a
    module object's lands in its module's package directory
    (:func:`module_package_resolved`, where `jm object` writes it), a
    standalone object's in ``src/<pkg>/benchmarks/``. *module* is looked
    up when omitted; `jm remove` passes the one it was given, since the
    manifest may already have dropped the object.
    """
    if module is None:
        module = module_of(cfg, component)
    base = root / "src" / project_name(cfg)
    for part in module_package_resolved(cfg, module).split("/"):
        if part:
            base = base / part
    return base / PY_BENCH_DIR / f"bench_{component}.py"


def declined_python_benches(root: Path, cfg: dict) -> "list[str]":
    """Python benchmarks on disk for objects that declare they have none.

    gh-2316, the gh-1142 shape: the manifest says ``no_python_bench``, so
    the replay renders no ``bench_<obj>.py`` and nothing compares the file
    on disk against anything. The tree and the manifest disagree, and jm
    deletes nothing (`apply` never does), so this reports it: delete the
    file, or drop the key if declining it was the mistake. Read from the
    tree, relative to *root*, in object order.
    """
    out = []
    for comp in object_order(cfg):
        if not is_no_python_bench(cfg, comp):
            continue
        f = python_bench_file(root, cfg, comp)
        if f.is_file():
            out.append(f.relative_to(root).as_posix())
    return out


def is_exclusive(cfg: dict, component: str) -> bool:
    """Return True if the object's ``nogil`` calls refuse to overlap.

    ``exclusive = true`` (gh-3073): a GIL-free method called while another
    is still running on the same object raises ``RuntimeError`` instead of
    running a stateful kernel twice at once. Off, calls on one object may
    overlap, for a kernel that allows it.

    >>> is_exclusive({"fft": {"exclusive": True}}, "fft")
    True
    >>> is_exclusive({"fft": {}}, "fft")
    False
    """
    return _truthy(cfg.get(component, {}).get("exclusive"))


def is_serializable(cfg: dict, component: str) -> bool:
    """Return True if the component exposes a serializable-state triplet.

    The C core provides (sibling to reset; an object's scaffold writes a
    first version of all three, gh-1509):

        size_t <comp>_state_bytes(const <comp>_state_t *);
        void   <comp>_get_state(const <comp>_state_t *, void *blob);
        int    <comp>_set_state(<comp>_state_t *, const void *blob);

    jm then generates the Python binding (state_bytes/get_state/set_state) and
    a uniform round-trip CI test — the "elastic / pure-transducer" face.

    Works for both an object (top-level ``cfg[component]``) and a
    ``kind="handle"`` module (``cfg["module"][component]``, gh-403); the two
    namespaces never collide, so checking both is unambiguous.
    """
    if _truthy(cfg.get(component, {}).get("serializable")):
        return True
    return _truthy(
        cfg.get("module", {}).get(component, {}).get("serializable")
    )


#: The key naming a serializable ``set_state``'s status -> exception rows
#: (gh-2470). Named for the member it governs, as ``create_error`` is for
#: ``create()``; its rows are a method's ``status_errors`` rows.
SET_STATE_STATUS_ERRORS = "set_state_status_errors"


def set_state_status_errors(cfg: dict, component: str) -> "list[dict]":
    """The rows mapping ``<comp>_set_state``'s status to exceptions.

    Read from the same two tables `is_serializable` reads -- an object's
    ``[<comp>]`` and a ``kind = "handle"`` ``[module.<comp>]`` -- so the
    key sits beside the flag it refines. ``[]`` when undeclared, which
    renders ``set_state`` exactly as before the key existed.

    Examples
    --------
    >>> rows = [{"status": "E_NOMEM", "error": "MemoryError"}]
    >>> set_state_status_errors(
    ...     {"acq": {"serializable": "true",
    ...              "set_state_status_errors": rows}}, "acq")
    [{'status': 'E_NOMEM', 'error': 'MemoryError'}]
    >>> set_state_status_errors({"acq": {"serializable": "true"}}, "acq")
    []
    """
    for tbl in (cfg.get(component), cfg.get("module", {}).get(component)):
        if isinstance(tbl, dict) and tbl.get(SET_STATE_STATUS_ERRORS):
            return list(tbl[SET_STATE_STATUS_ERRORS])
    return []


def _set_state_status_errors_errors(cfg: dict) -> "list[str]":
    """Every ``set_state_status_errors`` no ``set_state`` would read (gh-2470).

    Two refusals: the key on a component that is not ``serializable`` --
    there is no ``set_state`` to raise from, so the rows would be recorded
    and dropped (the gh-1418 shape) -- and a row the shared validator
    (`_borrow.rows_why_not`) refuses on every other table face. No message
    slot is in scope: ``set_state`` takes nothing but the blob.

    Examples
    --------
    >>> rows = [{"status": "E_NOMEM", "error": "MemoryError"}]
    >>> _set_state_status_errors_errors(
    ...     {"acq": {"set_state_status_errors": rows}})[0].split(":")[0]
    '[acq] set_state_status_errors'
    >>> _set_state_status_errors_errors(
    ...     {"acq": {"serializable": "true",
    ...              "set_state_status_errors": rows}})
    []
    """
    from ._borrow import rows_why_not

    errors: list[str] = []
    tables = [(f"[{k}]", k, v) for k, v in cfg.items()]
    tables += [
        (f"[module.{k}]", k, v) for k, v in (cfg.get("module") or {}).items()
    ]
    for where, comp, tbl in tables:
        if not isinstance(tbl, dict) or SET_STATE_STATUS_ERRORS not in tbl:
            continue
        rows = tbl[SET_STATE_STATUS_ERRORS]
        if not _truthy(tbl.get("serializable")):
            errors.append(
                f"{where} {SET_STATE_STATUS_ERRORS}: maps the status "
                f"`set_state` returns, and '{comp}' is not serializable, so "
                "there is no set_state to raise from. Declare "
                '`serializable = "true"`, or drop the key.'
            )
            continue
        if not isinstance(rows, list) or not all(
            isinstance(r, dict) for r in rows
        ):
            errors.append(
                f"{where} {SET_STATE_STATUS_ERRORS}: must be a list of "
                '{status = "...", error = "..."} rows.'
            )
            continue
        why = rows_why_not(rows, f"{where} {SET_STATE_STATUS_ERRORS}", {})
        if why:
            errors.append(why)
    return errors


def step_delegates(cfg: dict, component: str) -> bool:
    """Return True if step() should be generated as a delegator to steps().

    gh-208: with ``step_delegates_to_steps = true`` the per-sample algorithm
    lives only in steps() and step() forwards to ``steps(.., 1)``, so the two
    stay byte-identical under ``-ffast-math``.
    """
    return _truthy(cfg.get(component, {}).get("step_delegates_to_steps"))


def module_init_fn(cfg: dict, module: str) -> str:
    """The C function *module*'s ``PyInit_`` ends by calling, or ``""``.

    gh-3174. ``[module.X] module_init_fn = "f"`` names ``int f(PyObject *m)``,
    which gets the finished module: 0 goes on, and anything else fails the
    import with the Python error *f* set. Not ``init_fn``, which on a handle
    module fills the handle in place (gh-315).

    >>> module_init_fn({"module": {"m": {"module_init_fn": "f"}}}, "m")
    'f'
    >>> module_init_fn({}, "m")
    ''
    """
    return str(
        cfg.get("module", {}).get(module, {}).get("module_init_fn", "") or ""
    )


def _module_init_fn_errors(cfg: dict) -> "list[str]":
    """Every ``module_init_fn`` that is not a C function name (gh-3174).

    >>> _module_init_fn_errors({"module": {"m": {"module_init_fn": "f"}}})
    []
    >>> _module_init_fn_errors({"module": {"m": {"module_init_fn": "1f"}}})
    ["[module.m]: module_init_fn '1f' is not a C function name"]
    """
    from ._borrow import _is_c_identifier

    return [
        f"[module.{name}]: module_init_fn {m['module_init_fn']!r} is not a "
        "C function name"
        for name, m in (cfg.get("module") or {}).items()
        if isinstance(m, dict)
        and "module_init_fn" in m
        and not (
            isinstance(m["module_init_fn"], str)
            and _is_c_identifier(m["module_init_fn"])
        )
    ]


def extra_types(cfg: dict, module: str) -> list[str]:
    """Return hand-declared extra Python type names for a module's PyInit_.

    Types listed here have ``PyType_Ready`` and ``PyModule_AddObject`` calls
    generated in the aggregator ``PyInit_<module>`` automatically, so they
    survive every ``jm apply`` / ``jm object`` call without a hand-patch.

    The types themselves must be defined in a ``*_extra.c`` file (which jm
    never modifies).  Declare them in TOML as:

    .. code-block:: toml

        [module.resample]
        extra_types = ["HalfbandDecimatorDp", "HalfbandDecimatorR2C"]
    """
    v = cfg.get("module", {}).get(module, {}).get("extra_types", [])
    return list(v) if isinstance(v, (list, tuple)) else []


def module_link_entries(cfg: dict, module: str) -> list:
    """Raw ``[module.X] extra_link_libs`` entries: names and
    ``{name, test_only}`` tables. For a caller that persists the list or
    builds a C test's link line; what ships is :func:`extra_link_libs`."""
    v = cfg.get("module", {}).get(module, {}).get("extra_link_libs", [])
    return list(v) if isinstance(v, (list, tuple)) else []


def extra_link_libs(cfg: dict, module: str) -> list[str]:
    """Return the extra link targets a module's shipped targets link.

    These are appended to the generated ``target_link_libraries`` block and
    survive every ``jm apply`` / ``jm object`` call.  Declare them in TOML as:

    .. code-block:: toml

        [module.resample]
        extra_link_libs = ["resamp_core", "hbdecim_core", "m"]

    gh-2955: a ``{ name = "x", test_only = true }`` entry is not one of
    them; it reaches the C test and benchmark only
    (:func:`test_only_libs` of :func:`module_link_entries`).

    >>> extra_link_libs({"module": {"m": {"extra_link_libs": [
    ...     "m", {"name": "t", "test_only": True}]}}}, "m")
    ['m']
    """
    return dep_names(shipped_deps(module_link_entries(cfg, module)))


def extra_include_dirs(cfg: dict, module: str) -> list[str]:
    """Return hand-declared extra include directories for a module's CMakeLists.

    Counterpart to :func:`extra_link_libs` for ``target_include_directories``.
    CMake variables (``${...}``) are honoured.  Declare in TOML as:

    .. code-block:: toml

        [module.source]
        extra_include_dirs = ["${DOPPLER_INCLUDE_DIR}"]
    """
    v = cfg.get("module", {}).get(module, {}).get("extra_include_dirs", [])
    return list(v) if isinstance(v, (list, tuple)) else []


#: gh-2608: jm's record, written only by :func:`record_applied`, of the
#: ``reexports`` submodules whose ``from .<sub> import ...`` statement the
#: last `apply` rendered into a module's ``__init__.py``. Nothing in the
#: statement itself tells jm's from an author's (gh-342), so this record is
#: what lets `apply` drop the import of a key that was renamed or removed.
APPLIED_REEXPORTS = "applied_reexports"


def applied_reexports(cfg: dict, module: str) -> "list[str]":
    """The submodules *module*'s last `apply` re-exported from (gh-2608).

    Empty when the record is absent -- a project not applied since the
    record existed, whose older lines are therefore never touched.

    >>> applied_reexports({"module": {"m": {"applied_reexports": ["a"]}}},
    ...                   "m")
    ['a']
    >>> applied_reexports({"module": {"m": {}}}, "m")
    []
    """
    raw = cfg.get("module", {}).get(module, {}).get(APPLIED_REEXPORTS, [])
    return [str(s) for s in raw] if isinstance(raw, list) else []


def module_reexports(cfg: dict, module: str) -> dict[str, list[str]]:
    """Return symbols a module's ``__init__.py`` re-exports from siblings.

    A module subpackage's generated ``__init__.py`` already re-exports its own
    C-extension types and functions. ``reexports`` additionally pulls names
    from a *sibling* extension in the same package — typically a
    ``no_generate`` module whose ``.pyi`` and binding are hand-written (e.g. a
    PyCapsule functional API) — folding them into both the import block and
    ``__all__`` so the glue stays hands-off and regenerates cleanly. Declare in
    TOML as an inline table mapping submodule -> exported names:

    .. code-block:: toml

        [module.ddc]
        objects = ["ddc", "ddcr"]
        reexports = { ddc_fn = [
            "ddcr_create", "ddcr_execute", "ddcr_destroy",
        ] }

    Returns ``{submodule: [name, ...]}`` in declared order (empty if unset).
    """
    raw = cfg.get("module", {}).get(module, {}).get("reexports", {})
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for sub, names in raw.items():
        if isinstance(names, (list, tuple)):
            out[str(sub)] = [str(n) for n in names]
    return out


def is_no_generate_module(cfg: dict, module: str) -> bool:
    """Return True if the module's files are entirely hand-written.

    A no_generate module gets only an add_subdirectory CMake entry from
    jm apply; no _ext.c, __init__.py, or test scaffolding is touched."""
    return _truthy(cfg.get("module", {}).get(module, {}).get("no_generate"))


def may_write_module_file(
    cfg: dict,
    module: "str | None",
    root: "Path | None" = None,
    path: "Path | None" = None,
) -> bool:
    """Whether a member verb may write *path* now -- or, with no *path*,
    any file of *module*.

    The one question a member verb's writes ask (gh-2116): every file
    `_object._regenerate_module_now` writes -- the per-object fragment, the
    aggregator, the module's CMakeLists, its ``__init__.py`` and ``.pyi``,
    the link-check table -- and every file a standalone object's re-render
    writes (`_glue.regenerate_standalone`, `jm method`'s own) passes through
    it, and so does the up-front refusal
    (`_regenerate.refuse_hand_written_member`), which asks with no *path*.
    *module* is the owning module, None for a standalone object.

    Two clauses. A ``no_generate`` module's files are all the author's.
    And a file the project names in ``[project] status_allow`` is
    hand-maintained (gh-2843), whatever marker it carries (gh-2906): a verb
    keeps it, and so does `jm apply` -- its reconcile
    (`_apply._overwrite_if_changed`, gh-441) and every writer with a route
    of its own (`_apply.held_writes`: the root CMakeLists splices, the
    ``__init__.py`` merges, the fragment doc refresh, the link-check table,
    the element contract, ...). That clause is about the file, so it needs
    *root* and *path*, and only a file that EXISTS is held: one being
    created is not anyone's yet. It does not reach the sacred ``_core.h`` /
    ``_core.c``, where jm writes the declaration a member needs rather than
    re-rendering.

    >>> cfg = {"module": {"hand": {"no_generate": "true"}, "gen": {}}}
    >>> may_write_module_file(cfg, "hand"), may_write_module_file(cfg, "gen")
    (False, True)
    >>> import tempfile
    >>> root = Path(tempfile.mkdtemp())
    >>> (root / "gen.pyi").write_text("")
    0
    >>> cfg["project"] = {"status_allow": ["*.pyi"]}
    >>> may_write_module_file(cfg, "gen", root, root / "gen.pyi")
    False
    >>> may_write_module_file(cfg, "gen", root, root / "new.pyi")
    True
    >>> may_write_module_file(cfg, None, root, root / "gen_ext.c")
    True
    """
    if module is not None and is_no_generate_module(cfg, module):
        return False
    if root is None or path is None or not path.is_file():
        return True
    from ._links import name_in

    # gh-2947: named by where the project has it, a link included.
    rel = name_in(path, root)
    return rel is None or not status_allowed(cfg, rel)


def hand_written_module(cfg: dict, component: str) -> "str | None":
    """The ``no_generate`` module that owns *component*, or None.

    An object in a ``no_generate`` module is the author's by declaration:
    `jm apply` writes none of it -- not its ``_core.c`` / ``_core.h``, not
    its binding fragment, ``.pyi`` or tests -- so no command may promise to
    write, rebuild or refresh it. This is the one question every such
    command asks (gh-2087, gh-2116, gh-2117): the rebuild verbs refuse on
    it (`_regenerate.refuse_hand_written`), the member verbs refuse on it
    (`_regenerate.refuse_hand_written_member`), and advice that would
    otherwise name `jm regenerate` names editing the C by hand instead
    (`_regenerate.rebuild_route`).

    >>> cfg = {"module": {"mod": {"objects": ["o"], "no_generate": "true"},
    ...                  "gen": {"objects": ["g"]}}}
    >>> hand_written_module(cfg, "o")
    'mod'
    >>> hand_written_module(cfg, "g") is None
    True
    >>> hand_written_module({"s": {}}, "s") is None
    True
    """
    module = component_module(cfg, component)
    if module is None or not is_no_generate_module(cfg, module):
        return None
    return module


def no_generate_findings(cfg: dict) -> "list[tuple[str, str]]":
    """``(module, problem)`` for every opt-out that does not say why (gh-1313).

    ``no_generate`` records THAT a module is hand-written and nothing about
    why, and the two reasons want opposite treatment: "jm cannot express this
    shape" is a standing decision with an issue that would change it, "nobody
    migrated it yet" is a TODO. Read cold they are identical, so the next
    reader re-derives the argument from the C -- which is how doppler's ring
    buffer came to be written up in gh-1299. It is this repo's carve-out rule
    applied to a downstream manifest: a carve-out states its reason where it
    is made.

    *problem* is:

    ``"unexplained"``
        ``no_generate`` with no ``no_generate_reason``, or a blank one.
    ``"stale"``
        a ``no_generate_reason`` on a module that is no longer
        ``no_generate``. A reason that outlives its opt-out reads as a claim
        about the module that is no longer true.

    Both gate ``jm status --check`` and neither is suppressible: each is
    cleared by writing, or deleting, one line.

    Examples
    --------
    >>> no_generate_findings({"module": {
    ...     "ring": {"no_generate": "true"},
    ...     "fft": {"no_generate": "true",
    ...             "no_generate_reason": "vendored pocketfft"},
    ...     "dsp": {"no_generate_reason": "left behind"},
    ... }})
    [('dsp', 'stale'), ('ring', 'unexplained')]
    """
    out = []
    for mod, data in sorted((cfg.get("module") or {}).items()):
        if not isinstance(data, dict):
            continue
        reason = str(data.get("no_generate_reason") or "").strip()
        if is_no_generate_module(cfg, mod):
            if not reason:
                out.append((mod, "unexplained"))
        elif "no_generate_reason" in data:
            out.append((mod, "stale"))
    return out


def module_kind(cfg: dict, module: str) -> str | None:
    """Return the module's ``kind`` discriminant, if declared.

    ``kind = "capsule"`` selects the capsule generator: a module that exposes
    free functions over an opaque ``PyCapsule`` state (create / execute / reset
    / destroy / get_/set_) rather than a ``PyTypeObject`` per object (gh-286).
    A plain object-group module has no ``kind``."""
    return cfg.get("module", {}).get(module, {}).get("kind")


def is_capsule_module(cfg: dict, module: str) -> bool:
    """Return True if the module is a generated capsule extension (gh-286)."""
    return module_kind(cfg, module) == "capsule"


def capsule_backing(cfg: dict, module: str) -> str:
    """Return a capsule module's ``backing`` symbol prefix.

    The generated free functions wrap ``<backing>_state_t`` and call
    ``<backing>_create`` / ``<backing>_destroy`` / the declared methods, and
    are themselves named ``<backing>_create`` / ``<backing>_execute`` / …. For
    ``ddc_fn`` this is ``"ddcr"`` (→ ``ddcr_state_t``, ``ddcr_create``, …)."""
    return cfg.get("module", {}).get(module, {}).get("backing", "")


def capsule_name(cfg: dict, module: str) -> str:
    """Return a capsule module's ``PyCapsule`` name string.

    Defaults to ``<package>.<module>.<backing>_state`` when unset; an explicit
    ``capsule_name`` (e.g. ``"doppler.ddc.ddcr_state"``) overrides it."""
    return cfg.get("module", {}).get(module, {}).get("capsule_name", "")


def module_methods(cfg: dict, module: str) -> list[dict]:
    """Return a capsule module's declared ``[[module.X.methods]]`` (gh-286).

    Each is ``{name, arg_type?, return_type?, caller_out?, nogil?}``; ``create``
    and ``destroy`` are implicit and not listed."""
    return list(cfg.get("module", {}).get(module, {}).get("methods", []))


def module_properties(cfg: dict, module: str) -> list[dict]:
    """Return a capsule module's declared ``[[module.X.properties]]`` (gh-286).

    Each is ``{name, type, writable?}`` and yields a ``<backing>_get_<name>``
    free function (plus ``<backing>_set_<name>`` when ``writable``)."""
    return list(cfg.get("module", {}).get(module, {}).get("properties", []))


def kind_row_type(row: dict, where: str) -> str:
    """The C type of one argument row a capsule or handle module converts.

    gh-3003: a row that gives none is refused here, where every such row is
    read, as `_composer._field_fmt` refuses a composer field's (gh-1234). An
    ``object`` written on a handle's ``create_args`` left `apply` as a bare
    ``KeyError: 'type'``, though a reference is read on other tables.

    >>> kind_row_type({"name": "n", "type": "int"}, "handle module 'h' args")
    'int'
    >>> try:
    ...     kind_row_type({"name": "s", "object": "src"}, "handle module 'h'"
    ...                   " create_args")
    ... except Refusal as e:
    ...     print(str(e).split(";")[0])
    handle module 'h' create_args row 's': `object = "src"` is not read here
    """
    ctype = row.get("type")
    if ctype:
        return str(ctype)
    name = row.get("name", "<unnamed>")
    ref = row.get("object")
    why = (
        f'`object = "{ref}"` is not read here; an object reference is read '
        f"on an object's or a view's `init_params` and on a composer's "
        f"source field. This row crosses as one C value, so it needs a "
        f"`type`"
        if ref
        else "no `type`, the C type this row crosses as"
    )
    raise Refusal(f"{where} row '{name}': {why}.")


def module_init_params(cfg: dict, module: str) -> list[tuple]:
    """Return a capsule module's create() ``[[module.X.init_params]]`` as
    ``(name, type, default)`` triples — the args of ``<backing>_create``."""
    where = f"capsule module '{module}' init_params"
    return [
        (p["name"], kind_row_type(p, where), p.get("default", ""))
        for p in cfg.get("module", {}).get(module, {}).get("init_params", [])
    ]


def module_doc(cfg: dict, module: str) -> str:
    """Return the module's declared documentation, or ``""``.

    Canonical reader for ``[module.X] doc`` (gh-645). A module is the one
    surface with no header to derive from -- its ``m_doc`` and its re-export
    ``__init__.py`` are both wholly jm-generated -- so the manifest is the only
    place an author can say what the module is for. The same string feeds both
    faces: the extension's ``m_doc`` (what ``help(pkg.mod)`` prints) and a real
    module docstring on the shim (what griffe/mkdocstrings reads for the
    module's page).

    Examples
    --------
    >>> module_doc({"module": {"agc": {"doc": "Gain control."}}}, "agc")
    'Gain control.'
    >>> module_doc({"module": {"agc": {}}}, "agc")
    ''
    """
    return str(cfg.get("module", {}).get(module, {}).get("doc", "") or "")


def module_package(cfg: dict, module: str) -> str:
    """Return the package directory a module's Python artifacts land in.

    This is the canonical reader for ``[module.X] package`` and applies to
    *every* module kind — plain object groups (gh-523), capsules, composers and
    handles alike. A module frequently lives *inside* a sibling package rather
    than its own: doppler's ``ddc_fn`` capsule is built into the ``ddc``
    package so ``doppler.ddc`` can re-export its free functions, and its
    ``wfm_reader`` object module lands in the pre-existing ``wfm`` package
    beside ``Synth`` / ``Composer``. Declare it with::

        [module.wfm_reader]
        objects = ["wfm_reader"]
        package = "wfm"

    When unset the module's own ``pypath`` is used, so a standalone module
    (``<pkg>.<module>``) needs no key. This is the RAW reader: ``""`` means
    "not declared". :func:`module_package_resolved` fills the default in,
    and is what anything naming where a module's class lives must read.

    :func:`capsule_package` and :func:`handle_package` are kind-flavoured
    aliases that delegate here; there is exactly one implementation."""
    return cfg.get("module", {}).get(module, {}).get("package", "")


def module_package_resolved(cfg: dict, module: str) -> str:
    """The package directory a module's Python lands in, default filled in.

    THE one answer to "where does a module's class live" (gh-2054), for every
    module kind: ``[module.X] package`` (gh-523) when declared, else the
    module's own ``pypath``. It is a directory below ``src/<pkg>/``, ``/``
    separated for a nested module. Its ``__init__.py`` re-exports the
    module's classes, so ``<pkg>.<this, dotted>`` is the path a class
    imports from (`_docstring.class_import_path` spells it); the module's
    per-object tests, and the gh-1404 element contract beside them, land in
    its ``tests/``.

    Every generated import of a module object's class reads this: the
    ``.pyi`` and runtime ``__doc__`` doctests, the element contract and its
    directory, the ``.pyi`` import of an ``object`` reference, and the
    apps. They spelled the module id's path instead, which is the class's
    home only while the module declares no ``package``: on doppler-shaped
    trees each named a module that does not hold the class.

    ``""`` for ``""``, a standalone object, whose class imports from the
    package root.

    Examples
    --------
    >>> module_package_resolved({"module": {"m": {"package": "wfm"}}}, "m")
    'wfm'
    >>> module_package_resolved({"module": {"dsp.filters": {}}}, "dsp.filters")
    'dsp/filters'
    >>> module_package_resolved({}, "")
    ''
    """
    return module_package(cfg, module) or module_paths(module).pypath


def capsule_package(cfg: dict, module: str) -> str:
    """Package directory a capsule module's ``.so`` / ``.pyi`` land in.

    Alias for :func:`module_package` — the key is not capsule-specific."""
    return module_package(cfg, module)


def capsule_header(cfg: dict, module: str) -> str:
    """Return the backing C API header a capsule binding must include.

    Defaults to ``<backing>/<backing>_core.h``; override when the backing
    object's public API is declared elsewhere — ``ddcr``'s lifecycle lives in
    ``ddc/ddc_core.h``, so ``ddc_fn`` sets ``header = "ddc/ddc_core.h"``."""
    return cfg.get("module", {}).get(module, {}).get("header", "")


def capsule_depends_on(cfg: dict, module: str) -> list:
    """Raw ``depends_on`` entries for a capsule module (strings / ``{name,link}``
    tables). The ``link = true`` cores are linked onto the generated ``.so``."""
    return list(cfg.get("module", {}).get(module, {}).get("depends_on", []))


def capsule_extra_link_libs(cfg: dict, module: str) -> list[str]:
    """Non-component link targets for a capsule ``.so`` (e.g. ``["m"]``).

    Names only: a table row is refused on a ``kind`` module, which has no C
    test for a ``test_only`` one to reach (`_keys.row_errors`)."""
    return extra_link_libs(cfg, module)


def is_composer_module(cfg: dict, module: str) -> bool:
    """Return True if the module is a generated *composer* extension (gh-287).

    A composer module is built on the capsule skeleton (gh-286) but adds a
    multi-source / segment / timeline composition data model and CPython OO
    types. It declares ``kind = "composer"`` and a set of sub-tables
    (``source`` / ``segment`` / ``timeline`` / ``oo`` / ``json``) describing how
    one or more ``generator`` source objects are summed, sequenced, and
    serialized. Subsumes doppler's hand-written ``wfmcompose_py`` extension."""
    return module_kind(cfg, module) == "composer"


def composer_sample_type(cfg: dict, module: str) -> bool:
    """Return True if a composer turns on the jm-app output axes (gh-287).

    When set, the generated CLI faces inherit ``--sample_type`` /
    ``--file-type`` / ``--endian`` / ``--record`` from ``jm app`` verbatim
    (``sample_type/file_type/endian`` stay owned by ``jm app`` — never
    re-declared in the enum SSOT)."""
    return _truthy(cfg.get("module", {}).get(module, {}).get("sample_type"))


def composer_source(cfg: dict, module: str) -> dict:
    """Return the composer ``[module.X.source]`` table (gh-287).

    Describes the composition-only fields layered on the composed generator's
    ``init_params`` — exactly the data ``wfm_source_t`` carries beyond
    ``wfm_synth_create()`` (wfm_compose.h:49). Keys:

    ``object``       the composed generator object name (e.g. ``"wfm_synth"``);
    ``enum_fields``  ``{field: enum_name}`` — int fields serialized as strings
                     via the ``[[enum]]`` SSOT (gh-285);
    ``extra_fields`` ``[{name, type, default?}, …]`` — scalar add-ons (level, snr);
    ``bytes_field``  ``{name, c, len}`` — an owned byte buffer (``bits``).

    A ``[[….source.fields]]`` entry also accepts an optional ``doc`` string,
    rendered as the field's numpy-parameter description in the ``.pyi``. A field
    with ``complex = true`` (C type ``float _Complex*``) takes a numpy complex64
    array, stored as an owned ``src-><name>`` / ``src->n_<name>`` pair — the
    complex analog of a ``bytes`` field (excluded from the generic JSON/CLI; it
    crosses via the getset or a ``to_json_fn``)."""
    return dict(cfg.get("module", {}).get(module, {}).get("source", {}))


def composer_segment(cfg: dict, module: str) -> dict:
    """Return the composer ``[module.X.segment]`` table (gh-287).

    Maps 1:1 to ``wfm_segment_t`` (wfm_compose.h:77). Keys: ``fields``
    (``[{name, type, default?}, …]`` — fs / num_samples / off_samples),
    ``sources`` (``"multi"`` to sum N sources per segment, ``"single"`` for
    one), and ``flat_sources`` (``true`` to proxy a single-source segment's
    source fields as read-only attributes — ``segment.freq`` reads
    ``segment.sources[0].freq``; gh-287 round 3 feature 4)."""
    return dict(cfg.get("module", {}).get(module, {}).get("segment", {}))


def composer_timeline(cfg: dict, module: str) -> dict:
    """Return the composer ``[module.X.timeline]`` table (gh-287).

    Keys: ``loop`` — the ordered loop modes (e.g. ``["once","repeat",
    "continuous"]``) mapping to the ``repeat`` / ``continuous`` create flags."""
    return dict(cfg.get("module", {}).get(module, {}).get("timeline", {}))


def composer_oo(cfg: dict, module: str) -> dict:
    """Return the composer ``[module.X.oo]`` table (gh-287).

    Keys: ``factories`` (the convenience constructors — ``tone`` / ``bpsk`` /
    … — exposed alongside the generated CPython types), ``discriminant`` (the
    source field each factory presets) and ``composer_type_name``."""
    return dict(cfg.get("module", {}).get(module, {}).get("oo", {}))


def composer_stream(cfg: dict, module: str) -> dict:
    """Return the composer ``[module.X.composer]`` table (gh-287 round 3).

    Composer-level ergonomics generated into the ``.so``. Keys:

    ``stream``    ``true`` to generate a ``<Composer>.stream(block=4096)``
                  method returning an iterator that drains ``execute`` (the
                  ``for blk in c.stream(n):`` convenience);
    ``stream_block_default``  its block when none is given (4096);
    ``stream_doc``  the docstring it shows;
    ``realtime``  a clock to pace ``stream()`` by, and ``block_seconds``, how
                  long a block is when it is paced and none is given;
    ``to_dict``   ``true`` to generate a ``<Composer>.to_dict()`` returning the
                  resolved composition (``repeat`` / ``continuous`` / nested
                  ``segments``) as a plain dict — the generic introspection
                  primitive any sidecar metadata (SigMF, BLUE, …) is built from
                  in Python, so jm generates none of those formats itself."""
    return dict(cfg.get("module", {}).get(module, {}).get("composer", {}))


def composer_stream_block(cfg: dict, module: str) -> "int | str":
    """The block a composer's ``stream()`` reads when none is given.

    gh-3172. ``[module.X.composer] stream_block_default``, a number or a C
    constant's name (`stream_block`), else 4096. ``compose()`` joins its
    blocks, so its own default changes no result and stays 4096.

    >>> composer_stream_block({}, "m")
    4096
    """
    return stream_block(
        composer_stream(cfg, module).get("stream_block_default"), 4096
    )


def composer_json(cfg: dict, module: str) -> bool:
    """Return True if a composer generates ``to_json`` / ``from_json`` (gh-287).

    The JSON shape is derived from ``source.fields`` / ``segment.fields`` and
    the ``[[enum]]`` SSOT (enums serialize as strings), so the recorded spec
    round-trips byte-for-byte (wfm_compose.h:143)."""
    return _truthy(
        cfg.get("module", {}).get(module, {}).get("json", {}).get("enabled")
    )


def composer_settings(cfg: dict, module: str) -> list[dict]:
    """Return a composer's ``[[module.X.settings]]`` rows (gh-1126).

    A **post-construction setting**: a scalar the backing exposes through a C
    setter/getter pair and that is set once, after ``create_fn`` returns and
    before the first ``execute()``.

    It is deliberately not a ``create_fn`` argument. ``create_fn`` is the
    backing's own C API, and widening its arity to carry a mode the backing
    chose to expose as a setter would be jm dictating that API. doppler's
    ``wfm_compose_set_seed_advance`` is the shape: the scene JSON carries it,
    the generated ``from_json`` honours it, and before this the object face
    could not reach it at all — so a caller who wanted the setting had to
    hand-write the JSON.

    Row keys: ``name``, ``setter_fn``, ``getter_fn``, ``type``, and an
    optional ``enum`` naming a ``[[enum]]`` SSOT for a string-valued one.
    """
    rows = cfg.get("module", {}).get(module, {}).get("settings", [])
    return [dict(r) for r in rows if isinstance(r, dict)]


def composer_serializers(cfg: dict, module: str) -> list[dict]:
    """Return a composer's ``[[module.X.serializers]]`` — additional **delegated**
    serializers (gh-317). Each is ``{name, fn, returns?, params?[]}`` and emits a
    ``<Composer>.<name>(<params>) -> <returns>`` method that calls the C
    ``fn(<params>, segs, n)`` over the composer's resolved segments.

    This is the sanctioned mechanism for **domain wire formats** jm generates
    none of (SigMF, BLUE, …): the project hand-writes the C serializer, jm
    generates the typed method over the resolved spec (gh-313 — the delegation
    is a deliberate carve-out, not drift). Each param is ``{name, type, enum?,
    default?}`` (enums cross as validated SSOT strings).

    An optional ``header`` key (gh-343) is ``#include``-d in the generated
    ``<module>_ext.c`` so the serializer ``fn``'s declaration is in scope — the
    fn lives in an arbitrary project header, not an auto-included
    ``<dep>_core.h``, so without it the call is an implicit declaration that
    miscompiles."""
    v = cfg.get("module", {}).get(module, {}).get("serializers", [])
    return list(v) if isinstance(v, (list, tuple)) else []


def functions_in_core(cfg: dict, module: str) -> bool:
    """Return True if the module's free functions live in ``<module>_core.c``
    as one translation unit, rather than one ``.c`` per function (gh-247).

    Off by default (each function gets its own sacred ``<fn>.c``). When on,
    ``jm function`` appends each stub to the shared ``<module>_core.c`` — so
    `static` helpers can be shared and the module is one TU — and the
    CMakeLists lists only ``<module>_core.c``."""
    return _truthy(
        cfg.get("module", {}).get(module, {}).get("functions_in_core")
    )


# ── handle modules (gh-306) ──────────────────────────────────────────────────
#
# A ``kind = "handle"`` module is the *intersection* of the capsule generator
# (gh-286 — opaque hand-C backing + lifecycle + numpy marshaling) and the
# composer generator (gh-287 — a typed ``PyTypeObject`` face): it emits one
# CPython class over an OPAQUE hand-C resource handle (e.g. ``Writer`` over
# ``wfm_writer_t``). The accessors below mirror the ``capsule_*`` / ``composer_*``
# drill-down pattern; like every jm reader, unknown keys pass through (no schema
# validation) so the surface is purely additive.


def is_handle_module(cfg: dict, module: str) -> bool:
    """Return True if the module is a generated *handle* extension (gh-306).

    A handle module declares ``kind = "handle"`` and templates the
    capsule-backed typed-resource archetype once: an opaque create → handle, a
    typed ``PyTypeObject`` with methods over the handle, properties decoded from
    a shared C getter, a context-manager / idempotent-close RAII protocol, and
    an optional weak-symbol backend guard."""
    return module_kind(cfg, module) == "handle"


def handle_backing(cfg: dict, module: str) -> str:
    """Return a handle module's ``backing`` symbol prefix.

    The opaque resource type defaults to ``<backing>_t`` and the lifecycle
    functions to ``<backing>_open`` / ``<backing>_close``; ``wfm_writer`` →
    ``wfm_writer_t``, ``wfm_writer_open``, ``wfm_writer_close``, …."""
    return cfg.get("module", {}).get(module, {}).get("backing", "")


def handle_type(cfg: dict, module: str) -> str:
    """Return the opaque C handle type — defaults to ``<backing>_t``.

    The generated struct stores a ``<handle_type> *`` and never introspects it;
    its lifetime is owned by ``create_fn`` / ``close_fn``."""
    backing = handle_backing(cfg, module)
    return (
        cfg.get("module", {})
        .get(module, {})
        .get("handle_type", f"{backing}_t" if backing else "")
    )


def published_capsule(cfg: dict, module: str) -> str:
    """The ``PyCapsule`` name a handle or composer module publishes, or ``""``.

    When set, the generated type gains a ``_capsule`` property lending its
    pointer -- a handle's opaque ``<handle_type> *`` (gh-794), a composer's
    ``<sym>_state_t *`` (gh-2346) -- borrowed and non-owning, exactly as an
    object's gh-788 gap-4 property does, so either drops straight into a
    gh-432 method param or a gh-790 constructor with no change on the
    consuming side.

    One reader for both kinds, so the two spellings below mean one thing
    wherever they are written. A composer is the second shape built to be
    borrowed from: a writer annotating a capture with a scene's segments
    needs the scene, and before gh-2346 a composer accepted `capsule_name`
    (a shared module key) and silently did nothing with it.

    A handle is the shape most likely to be on the *giving* end of a capsule —
    it exists to wrap a long-lived resource another component wants to borrow —
    and before this it was the only kind that could not give one.

    Falls back to the module's ``capsule_name`` (which a ``kind = "capsule"``
    module already uses for the same purpose) so the two kinds spell one idea
    one way; empty means the property is not generated at all, leaving every
    existing handle module byte-identical.
    """
    m = cfg.get("module", {}).get(module, {})
    return str(m.get("capsule") or m.get("capsule_name") or "")


def handle_type_name(cfg: dict, module: str) -> str:
    """Return the Python class name the handle module registers (``"Writer"``).

    Defaults to the ``type_name`` key; falls back to the CamelCased backing."""
    tn = cfg.get("module", {}).get(module, {}).get("type_name")
    if tn:
        return tn
    backing = handle_backing(cfg, module)
    return (
        "".join(p.capitalize() for p in backing.split("_")) if backing else ""
    )


def handle_create_fn(cfg: dict, module: str) -> str:
    """Return the C constructor a handle's ``tp_init`` calls.

    Coerces the declared ``create_args`` and calls
    ``<handle_type> *create_fn(...)``; a NULL return becomes a ``tp_init``
    error. Defaults to ``<backing>_open``."""
    backing = handle_backing(cfg, module)
    return module_create_fn(cfg, module, f"{backing}_open" if backing else "")


def module_create_fn(cfg: dict, module: str, default: str) -> str:
    """A kind module's declared ``create_fn``, else *default*.

    The one reading of the key for every kind that honours it: a handle
    defaults to ``<backing>_open`` (:func:`handle_create_fn`), a composer to
    ``<backing>_create`` (``_composer.composer_create_fn``, gh-1758).

    >>> module_create_fn({"module": {"m": {"create_fn": "f"}}}, "m", "d")
    'f'
    >>> module_create_fn({"module": {"m": {}}}, "m", "d")
    'd'
    """
    return cfg.get("module", {}).get(module, {}).get("create_fn", default)


def handle_init_fn(cfg: dict, module: str) -> str:
    """Return a handle's **init-in-place** constructor, if any (gh-315).

    An alternative to ``create_fn``: instead of ``T *create_fn(args)`` that
    allocates and returns the handle, ``void init_fn(T *obj, args…)`` inits a
    caller-allocated struct. When set, ``tp_init`` mallocs ``sizeof(<handle_type>)``,
    calls ``init_fn(self->h, args…)``, and ``close``/``tp_dealloc`` ``free`` it
    (after an optional ``close_fn`` that finalizes owned members). Mutually
    exclusive with ``create_fn``; unset by default."""
    return cfg.get("module", {}).get(module, {}).get("init_fn", "")


def handle_create_error(cfg: dict, module: str) -> str:
    """Exception class for a handle's ``create_fn`` failure (gh-514).

    The handle counterpart of :func:`create_error`. The two cannot share one
    accessor because a handle's keys live under ``[module.<name>]`` while an
    object's live in its own top-level table, so ``create_error(cfg, comp)``
    silently returned "" for every handle — the whole defect in gh-514.

    Empty means undeclared, which keeps the historical blanket
    ``RuntimeError: <create_fn> failed``.
    """
    return cfg.get("module", {}).get(module, {}).get("create_error", "")


def handle_create_error_message(cfg: dict, module: str) -> str:
    """Message paired with `handle_create_error` ("" if undeclared)."""
    return (
        cfg.get("module", {}).get(module, {}).get("create_error_message", "")
    )


def handle_create_args(cfg: dict, module: str) -> list[dict]:
    """Return a handle's ``[[module.X.create_args]]`` — the ``create_fn`` args.

    Each is ``{name, type, enum?, default?, kwonly?}``. ``type`` is a scalar C
    type (coerced via :data:`_types._CTYPE_META`), ``"path"`` (an ``os.fspath``
    coercion crossing as ``O&`` + ``PyUnicode_FSConverter``), or carries an
    ``enum`` (a string parsed to the C int via the ``[[enum]]`` SSOT)."""
    return list(cfg.get("module", {}).get(module, {}).get("create_args", []))


def handle_create_post(cfg: dict, module: str) -> list[dict]:
    """Return a handle's ``[[module.X.create_post]]`` post-create setters.

    Each is ``{fn, when?, arg?}`` — a C call run after ``create_fn`` succeeds,
    optionally guarded by a truthy init arg (``when = "headroom"``) and passed a
    verbatim-C argument expression (``arg = "pow(10, -headroom/20)"``)."""
    return list(cfg.get("module", {}).get(module, {}).get("create_post", []))


def handle_factories(cfg: dict, module: str) -> list[dict]:
    """Return a handle's ``[[module.X.factories]]`` — module-level alternate
    constructors (gh-565).

    Each is ``{name, create_fn, init_params}``: a module-level function that
    parses its ``init_params`` (a ``bytes`` blob or a ``path``, or scalars),
    calls ``create_fn`` to build a FRESH handle, wraps it in the module's typed
    class, and returns it — e.g. ``PlanFromBlob(blob) -> Plan`` over
    ``wfm_plan_restore``. The write twin of a ``returns = "bytes"`` method; the
    two together give zero-binding save/restore. ``init_params`` reuse the same
    ``{name, type, default?}`` shape as ``create_args``."""
    return list(cfg.get("module", {}).get(module, {}).get("factories", []))


def handle_methods(cfg: dict, module: str) -> list[dict]:
    """Return a handle's ``[[module.X.methods]]`` — handle methods.

    Each is ``{name, fn, args?, returns?, nogil?}`` and yields a
    ``tp_methods`` entry calling ``fn(self->h, …)``. ``args`` are scalars or one
    array-in (marshaled like the capsule numpy path); ``returns`` is a scalar
    type or an array form (``"int_in -> array"``)."""
    return list(cfg.get("module", {}).get(module, {}).get("methods", []))


def handle_getters(cfg: dict, module: str) -> list[dict]:
    """Return a handle's ``[[module.X.getters]]`` — decoded-getter properties.

    Each is ``{fn, out, cache?, fields:[…]}``: one C getter ``fn(self->h, &tmp)``
    fills an ``out``-typed struct, and each declared field decodes one property
    from it. A field is ``{name, from?, type, enum?, scale?, expr?}`` — plain
    (``_to_py(tmp.<from|name>)``), ``enum`` (index → string), ``scale``
    (multiply), or ``expr`` (verbatim C over ``tmp.<f>`` + stashed inits).
    ``cache = true`` resolves the getter once in ``tp_init`` (fixed metadata)."""
    return list(cfg.get("module", {}).get(module, {}).get("getters", []))


def handle_context(cfg: dict, module: str) -> bool:
    """Return True if the handle generates the context-manager protocol.

    ``__enter__`` returns ``self``; ``__exit__`` calls ``close``. Independent of
    the always-generated idempotent ``close`` + ``tp_dealloc``."""
    return _truthy(
        cfg.get("module", {}).get(module, {}).get("context_manager")
    )


def handle_close_fn(cfg: dict, module: str) -> str:
    """Return the idempotent destructor a handle's ``close`` / ``tp_dealloc``
    call. Defaults to ``<backing>_close``."""
    backing = handle_backing(cfg, module)
    return (
        cfg.get("module", {})
        .get(module, {})
        .get("close_fn", f"{backing}_close" if backing else "")
    )


def handle_close_returns(cfg: dict, module: str) -> str:
    """Return the C return type of a handle's ``close_fn``, if it reports a
    status code (gh-178 review #5).

    Defaults to ``""`` — ``close_fn`` is treated as ``void`` and its result is
    ignored, matching most destructors. When set (``close_returns = "int"``),
    the generated ``close()`` captures the return value and raises
    ``RuntimeError`` on a non-zero code (``wfm_writer_close`` patches the BLUE
    header on close and can fail on a short write). ``tp_dealloc`` and the
    re-``__init__`` teardown still ignore it — neither may raise."""
    return cfg.get("module", {}).get(module, {}).get("close_returns", "")


def handle_optional_backend(cfg: dict, module: str) -> str:
    """Return the weak symbol a handle's ``tp_init`` guards on, if any.

    When set (``optional_backend = "wfm_zmq_sink_open"``), the backing is
    declared as a weak extern and ``tp_init`` raises ``NotImplementedError`` when
    the symbol resolves to NULL — the "not on this platform" path."""
    return cfg.get("module", {}).get(module, {}).get("optional_backend", "")


# The package / header / depends_on / extra_link_libs keys behave exactly as
# their capsule twins; expose handle-named aliases so the generator reads a
# consistent ``handle_*`` surface (and a future schema split stays cheap).


def handle_package(cfg: dict, module: str) -> str:
    """Package directory a handle module's ``.so`` / ``.pyi`` land in.

    Like a capsule module, a handle frequently lives *inside* a sibling package
    (doppler's ``Writer`` lands in the ``wfm`` package). Defaults to the
    module's own ``pypath`` when unset. See :func:`module_package`."""
    return module_package(cfg, module)


def handle_header(cfg: dict, module: str) -> str:
    """Backing C API header a handle binding must include.

    Defaults to ``<backing>/<backing>_core.h`` (filled by the generator). See
    :func:`capsule_header`."""
    return capsule_header(cfg, module)


def handle_header_resolved(cfg: dict, module: str) -> str:
    """The header a handle binding includes, WITH the default filled in.

    :func:`handle_header` is the raw reader and answers ``""`` when the key is
    absent; the default -- ``<backing>/<backing>_core.h`` -- was spelled at the
    call site instead, as ``C.handle_header(...) or f"{backing}/{backing}_core.h"``.
    That is fine with one caller and a drift risk with two, and gh-1227 was
    about to add a second: an `object` reference resolving a handle needs the
    same header the handle's own binding includes, or the consumer's `_core.h`
    names a type it never included.

    So the fallback lives here once. :func:`handle_header` stays raw on
    purpose -- `_handle.enrich_from_header` wants "absent" to mean "no header
    to read docs from", not "try the default path", and conflating those would
    make it go looking for a file the project never wrote.
    """
    backing = handle_backing(cfg, module)
    return handle_header(cfg, module) or (
        INC.core_include(backing, cfg) if backing else ""
    )


def handle_package_resolved(cfg: dict, module: str) -> str:
    """The package path a handle's artifacts land in, with the default filled.

    Same argument as :func:`handle_header_resolved`: three call sites spelled
    ``C.handle_package(cfg, m) or mp.pypath`` inline, and gh-1227's `.pyi`
    import needed a fourth. One answer to "where does this class live", read
    by the handle's own writers and by any consumer naming it -- and the key
    is not handle-specific, so the answer is :func:`module_package_resolved`'s
    (gh-2054).
    """
    return module_package_resolved(cfg, module)


def handle_depends_on(cfg: dict, module: str) -> list:
    """Raw ``depends_on`` entries for a handle module; ``link = true`` cores are
    linked onto the generated ``.so``. See :func:`capsule_depends_on`."""
    return capsule_depends_on(cfg, module)


def handle_extra_link_libs(cfg: dict, module: str) -> list[str]:
    """Non-component link targets for a handle ``.so`` (e.g. ``["m"]``).
    See :func:`capsule_extra_link_libs`."""
    return capsule_extra_link_libs(cfg, module)


def c_deps(cfg: dict) -> list[str]:
    """Return C-only dependency subdirectory names declared under [project].

    These are pure-C libraries (no Python extension) whose add_subdirectory
    entries are maintained by jm apply inside the Components sentinel."""
    return list(cfg.get("project", {}).get("c_deps", []))


def umbrella_components(cfg: dict) -> list[str]:
    """Whose ``_core.h`` the umbrella header includes, in order (gh-3133).

    Every generated object (:func:`object_order`), then the cname of each
    module that declares functions, module by module: those functions are
    public C in ``<cname>_core.h``, and the umbrella listed objects only, so
    a caller who included it could not call them. A name in both lists -- a
    module sharing its header with an object -- is given once. A
    ``no_generate`` module contributes none, as in :func:`object_order`: jm
    wrote it no header. :func:`umbrella_include` is how it names its own.

    >>> umbrella_components({
    ...     "project": {}, "gain": {}, "agc": {},
    ...     "module": {
    ...         "agc": {"objects": ["agc"], "functions": [{"name": "f"}]},
    ...         "dsp.util": {"objects": [], "functions": [{"name": "g"}]},
    ...         "empty": {"objects": []},
    ...     },
    ... })
    ['gain', 'agc', 'dsp_util']
    """
    return list(
        dict.fromkeys(
            object_order(cfg)
            + [
                module_paths(m).cname
                for m in modules(cfg)
                if module_functions(cfg, m)
                and not is_no_generate_module(cfg, m)
            ]
        )
    )


def umbrella_include(cfg: dict) -> list[str]:
    """``[project] umbrella_include``: public headers jm did not generate,
    which the umbrella includes after its own (gh-3133).

    Each is relative to the project's header directory, without the
    package: ``"stream/stream.h"`` is included as
    ``<pkg>/stream/stream.h`` in the layout that prefixes it."""
    return list(cfg.get("project", {}).get("umbrella_include", []))


def umbrella_include_errors(
    cfg: dict, root: "Path | None" = None
) -> list[str]:
    """Why ``[project] umbrella_include`` cannot be honoured, if it cannot.

    Without *root*, what the manifest alone shows; :func:`load` asks that.
    With *root*, also that each header is there. `apply` and `status` ask it,
    not `load`, so a verb that has nothing to do with the umbrella still runs.

    >>> umbrella_include_errors({"project": {"umbrella_include": ["a/b.h"]}})
    []
    >>> for e in umbrella_include_errors(
    ...     {"project": {"umbrella_include": ["../b.h", "o/o_core.h"]}, "o": {}}
    ... ):
    ...     print(e)
    [project] umbrella_include: '../b.h' is not a header path relative to \
the project's header directory, such as "stream/stream.h".
    [project] umbrella_include: jm already includes 'o/o_core.h' in the \
umbrella header; remove it from the list.
    """
    from . import _incpath as INC

    where = "[project] umbrella_include"
    value = cfg.get("project", {}).get("umbrella_include", [])
    if not isinstance(value, list) or not all(
        isinstance(v, str) for v in value
    ):
        return [f"{where} must be a list of header paths, got {value!r}"]
    own = {
        INC.named_header("core", c, cfg) for c in umbrella_components(cfg)
    } | {f"{project_name(cfg)}.h" if "name" in cfg.get("project", {}) else ""}
    errors = []
    for i, name in enumerate(value):
        parts = name.split("/")
        if (
            not _re.fullmatch(r"[\w.+\-/]+", name)
            or not all(parts)
            or {".", ".."} & set(parts)
        ):
            errors.append(
                f"{where}: {name!r} is not a header path relative to the "
                'project\'s header directory, such as "stream/stream.h".'
            )
        elif name in own:
            errors.append(
                f"{where}: jm already includes {name!r} in the umbrella "
                "header; remove it from the list."
            )
        elif name in value[:i]:
            errors.append(f"{where} lists {name!r} twice.")
        elif (
            root is not None
            and not INC.resolve(root, INC.include(name, cfg)).is_file()
        ):
            errors.append(
                f"{where}: {name!r} names no file: there is no "
                f"{INC.rel(name, cfg)}."
            )
    return errors


def status_allow(cfg: dict) -> list[str]:
    """Return path patterns under [project] that `jm status` treats as
    known-accepted deviations (reported but not counted as drift).

    Each entry is an exact POSIX relative path or an fnmatch glob, e.g.
    ``status_allow = ["native/inc/ddc/ddc_core.h", "native/inc/*/legacy_*.h"]``.
    Pairs with the ``--allow`` CLI flag (gh-140).

    **An entry exempts the FILE, not the finding that prompted it.** One
    matcher serves every check, so a pattern added to accept (say) a drifted
    constructor also accepts that file's ``stale``/``missing`` classification,
    and the next genuine divergence in it is masked. That breadth is
    deliberate — one mechanism is worth more than a key per check — but it is
    wider than the reasoning of the person adding the entry, who is usually
    thinking about one parameter. Prefer the narrowest path that covers the
    case, and expect the exemption to be re-examined rather than permanent:
    ``jm status`` lists allowed deviations precisely so a stale entry can be
    spotted and removed (gh-823).

    Never suppressed, whatever the pattern: a dropped ``.pyi`` symbol
    (gh-426) and a default-doc mismatch (gh-442), which are content loss
    rather than accepted difference."""
    return list(cfg.get("project", {}).get("status_allow", []))


def status_allowed(cfg: dict, rel: str) -> bool:
    """True when *rel* matches a ``[project] status_allow`` pattern (gh-441).

    One predicate for every writer that honours the list -- `apply`'s
    reconcile (`_apply._overwrite_if_changed`) and a member verb's writes
    (:func:`may_write_module_file`, gh-2843) -- so a writer that re-renders a
    file by some other route cannot quietly stop honouring it. *rel* is
    project-relative, POSIX; an entry is an exact path or an fnmatch glob.

    >>> cfg = {"project": {"status_allow": ["native/inc/*/legacy_*.h"]}}
    >>> status_allowed(cfg, "native/inc/p/legacy_x.h")
    True
    >>> status_allowed(cfg, "native/inc/p/x.h"), status_allowed(cfg, "")
    (False, False)
    """
    return bool(rel) and any(
        rel == pat or _fnmatch.fnmatch(rel, pat) for pat in status_allow(cfg)
    )


def strict_examples(cfg: dict) -> bool:
    """True when an overlong authored ``@code`` line should fail the gate.

    gh-760. gh-752 gave `jm status --check` a burn-down *count* of authored
    example lines too wide for their generated stub, and printing a count is
    right while a project is sweeping. It is not enough afterwards: once the
    number reaches zero nothing stops the next line, so the sweep has to be
    re-run periodically forever.

    Off by default, so no existing consumer goes red mid-sweep, and
    declarative rather than a CI flag — like ``platforms`` and
    ``status_allow``, it travels with the repo rather than living in one
    invocation that a second workflow can forget.

    The enforcement can only live here. A formatter cannot do it: fed a
    doctest at a 79-column limit, clang-format reflows the block as prose,
    orphaning a comment onto its own line where doctest reads it as expected
    output and swallowing the real expected value onto a continuation. It
    reports success while destroying both examples — so this has to be a
    *checker*, never a fixer. And a downstream `.pyi` lint fires one
    transform too late, points at a generated file the author must not edit,
    and cannot state the budget, which is per-destination-indent and
    jm-internal.
    """
    return _truthy(cfg.get("project", {}).get("strict_examples", False))


def enums(cfg: dict) -> dict[str, list[str]]:
    """Return the project's named string-enums, ``{name: [values, …]}``.

    Declared once at the top level as a single-source-of-truth so the same
    ordered value set feeds every face (C choice tables, JSON, choice flags,
    bindings) instead of being re-spelled per parameter:

    .. code-block:: toml

        [[enum]]
        name = "wfm_type"
        values = ["tone", "noise", "pn", "bpsk", "qpsk", "chirp", "bits"]

    Value order *is* the C integer value — append-only, never reorder. A
    parameter refers to one with ``type = "enum:wfm_type"`` (see
    :func:`resolve_enum_type`). An optional ``doc`` is the docstring of the
    module attribute the enum is published under (gh-2606), carried on
    :class:`EnumChoices` beside ``enumerators``."""
    out: dict[str, list[str]] = {}
    for e in cfg.get("enum", []):
        name = e.get("name")
        if name:
            out[name] = EnumChoices(
                e.get("values", []),
                e.get("enumerators") or None,
                doc=str(e.get("doc") or "").strip(),
            )
    return out


#: gh-2941: ``[project.applied_enums]``, jm's record of each derived-number
#: enum's order as a full `apply` last rendered it: ``<enum> = [values]``.
#: Written only by :func:`record_applied`; read by :func:`renumbered`.
APPLIED_ENUMS = "applied_enums"


def derived_enum_orders(cfg: dict) -> "dict[str, list[str]]":
    """Every ``[[enum]]`` whose C ints jm derives from position (gh-2941).

    Position is the C int by contract unless the enum declares
    ``enumerators`` (gh-1450): then each value binds to the author's C
    constant, its number is pinned, and an order says nothing.

    >>> derived_enum_orders({"enum": [
    ...     {"name": "m", "values": ["a", "b"]},
    ...     {"name": "k", "values": ["x"], "enumerators": ["K_X"]}]})
    {'m': ['a', 'b']}
    """
    # The raw rows, not `enums()`: `save` asks this of every manifest it
    # writes, before anything has checked the rows' shapes.
    return {
        e["name"]: list(e["values"])
        for e in cfg.get("enum") or []
        if isinstance(e.get("name"), str)
        and e["name"]
        and not e.get("enumerators")
        and isinstance(e.get("values"), (list, tuple))
        and all(isinstance(v, str) for v in e["values"])
    }


class Renumbered(NamedTuple):
    """An enum whose order moved off its record by more than an append."""

    name: str
    recorded: "list[str]"
    now: "list[str]"

    def describe(self) -> str:
        return (
            f"[[enum]] {self.name}: {', '.join(self.recorded)} -> "
            f"{', '.join(self.now)}. Its position is its C int, so every "
            "value already stored -- in a file, a serialized state, a peer "
            "built against the old header -- now means another choice."
        )


def renumbered(cfg: dict) -> "list[Renumbered]":
    """Each derived-number enum whose order differs from its record by more
    than an append (gh-2941): the one comparison `apply`'s refusal and
    `status`'s RENUMBER read.

    An enum with no record yet -- a first `apply`, or a project from before
    the record -- is never renumbered: there is nothing to compare.

    >>> cfg = {"project": {"applied_enums": {"m": ["a", "b"]}},
    ...        "enum": [{"name": "m", "values": ["a", "b", "c"]}]}
    >>> renumbered(cfg)
    []
    >>> cfg["enum"][0]["values"] = ["b", "a"]
    >>> [r.name for r in renumbered(cfg)]
    ['m']
    """
    record = (cfg.get("project") or {}).get(APPLIED_ENUMS) or {}
    out = []
    for name, now in derived_enum_orders(cfg).items():
        was = record.get(name)
        if was is not None and now[: len(was)] != list(was):
            out.append(Renumbered(name, list(was), now))
    return out


def enum_record(
    cfg: dict, accepted: "frozenset[str]" = frozenset()
) -> "dict[str, list[str]]":
    """The ``[project.applied_enums]`` record *cfg* should carry (gh-2941).

    One rule for both writers: `save`, so a verb leaves the record a later
    `apply` would, and `record_applied`, after a full `apply`. A
    derived-number enum is recorded when it has no record, and its record
    follows an append; an enum gone, or now pinned by ``enumerators``, drops
    out. A RENUMBERED enum keeps its record -- that is what `apply` refuses
    and `status` reports against -- unless it is *accepted*, which only
    ``jm apply --renumber`` passes.

    >>> cfg = {"project": {"applied_enums": {"m": ["a", "b"]}},
    ...        "enum": [{"name": "m", "values": ["b", "a"]},
    ...                 {"name": "n", "values": ["x"]}]}
    >>> enum_record(cfg)
    {'m': ['a', 'b'], 'n': ['x']}
    >>> enum_record(cfg, frozenset({"m"}))
    {'m': ['b', 'a'], 'n': ['x']}
    """
    record = (cfg.get("project") or {}).get(APPLIED_ENUMS) or {}
    out = {}
    for name, now in derived_enum_orders(cfg).items():
        was = record.get(name)
        if was is None or now[: len(was)] == list(was) or name in accepted:
            out[name] = now
        else:
            out[name] = list(was)
    return out


#: What taking the `enumerators` route costs where a module object's binding
#: fragment is the author's: `apply`'s refusal and `status`'s RENUMBER both
#: offer the route, so both say it (gh-2948).
ENUMERATORS_RERENDER = (
    "Binding `enumerators` changes what a function passes to C: in a module"
    " object's kept binding fragment, `apply` then names each function still"
    " passing positions. Delete each with its table row and apply again,"
    " which renders them."
)


def renumber_refusal(found: "list[Renumbered]") -> str:
    """`apply`'s refusal for *found*, naming both routes (gh-2941)."""
    names = " ".join(f"--renumber {r.name}" for r in found)
    return "\n".join(
        [*(r.describe() for r in found),
         "Append new values instead (only an append keeps every stored int), "
         "or bind each value to a C constant with `enumerators`, which pins "
         "its number (gh-1450). To renumber on purpose -- nothing stored "
         f"yet -- run `jm apply {names}`.",
         ENUMERATORS_RERENDER]
    )  # fmt: skip


class EnumChoices(list):
    """An ``[[enum]]``'s choices, carrying the C constant each binds to.

    gh-1450. The contract was *"order IS the C int"*, so a C API whose
    constants are not ``0..n-1`` -- a leading ``X_AUTO = -1``, a gap, a start
    at 1 -- could not be bound, and was bound WRONG without a diagnostic:
    the index went to a function typed as the author's enum. ``enumerators``
    (gh-901, until now read for docstrings alone) already names each
    choice's C constant; an enum that declares it now binds to it, and every
    table jm emits spells the constants by name, so the C compiler checks
    them and a renamed one fails the build instead of shifting a meaning.

    A list, so every face that reads choices is unchanged; the constants
    ride on the registry every face already takes, so a face cannot bind an
    enum without them. ``constants`` is ``None`` for an enum that declares
    none -- position is then the C int, exactly as before.

    ``doc`` (gh-2606) is the ``[[enum]]`` row's ``doc`` key, the docstring of
    the module attribute the enum is published under; ``""`` when the row
    declares none, and the stub then writes a generated one.
    """

    def __init__(self, values, constants=None, *, doc: str = "") -> None:
        super().__init__(values)
        self.constants = list(constants) if constants else None
        self.doc = doc


def codecs(cfg: dict) -> dict:
    """Return the project's declared variant codecs, ``{name: {…}}`` (gh-554).

    The manifest-owned SSOT (like :func:`enums`) behind zero-hand-binding
    read/write of discriminant-tagged binary values; a method packs one with
    ``codec = "<name>"`` and a container property decodes one the same way. The
    per-codec model helpers live in :mod:`just_makeit._codec`.
    """
    return cfg.get("codec", {}) or {}


def resolve_enum_type(cfg: dict, ptype: str) -> str:
    """Expand an ``enum:<name>`` reference to its ``string_enum:`` spec.

    Returns *ptype* unchanged when it is not an enum reference, so this is safe
    to apply to every parameter type. Resolution happens only on the codegen
    read path (e.g. :func:`init_params`); the manifest keeps the ``enum:``
    reference on disk. Raises ``ValueError`` for an undefined enum name."""
    if not ptype.startswith("enum:"):
        return ptype
    name = ptype[len("enum:") :]
    registry = enums(cfg)
    if name not in registry:
        known = ", ".join(sorted(registry)) or "(none declared)"
        raise ValueError(
            f"parameter type '{ptype}' references an undefined [[enum]] "
            f"'{name}'; declared enums: {known}"
        )
    from ._types import make_string_enum

    return make_string_enum(registry[name], registry[name].constants)


def resolve_init_param_tuples(cfg: dict, params: "list[tuple]") -> list[tuple]:
    """*params* with each ``enum:<name>`` type resolved, for rendering.

    The creation path's counterpart of :func:`_init_param_type` (gh-1489).
    ``jm object --init-param level:enum:level`` hands the generators the
    tuple ``parse_init_param_flag`` produced, which still carries the
    reference: the renderer has no ``[[enum]]`` registry and keys
    ``_CTYPE_META`` on the type. Resolution is for the RENDER only -- the
    caller persists the unresolved tuples, so the manifest keeps
    ``type = "enum:level"`` exactly as a hand-written table would, and
    ``jm script`` replays the reference rather than its expansion.

    An undefined enum name exits with :func:`resolve_enum_type`'s message,
    before anything is written.

    An ``object`` reference (gh-1224, slot 15) nothing has resolved yet --
    ``jm object --init-param src:object:nco``, whose parser leaves the
    type, capsule and header slots empty -- is resolved by the manifest
    path's own reading: the tuple is written as the dict the manifest will
    hold and projected back through :func:`_project_init_params`, so the
    first render and every later one read the reference one way. Before
    gh-2215 the empty type reached the renderer as ``_CTYPE_META['']``. A
    tuple that already carries its type -- `apply`'s replay passes the
    source manifest's resolved ones -- is left alone.

    >>> cfg = {"enum": [{"name": "lvl", "values": ["a", "b"]}]}
    >>> resolve_init_param_tuples(cfg, [("x", "enum:lvl", "b"), ("n", "int")])
    [('x', 'string_enum:a,b', 'b'), ('n', 'int')]
    """
    out: list[tuple] = []
    for p in params:
        try:
            if len(p) > 15 and p[15] and not p[1]:
                rec = init_param_tuple_to_dict(p)
                out.append(_project_init_params(cfg, [rec])[0])
                continue
            out.append((p[0], resolve_enum_type(cfg, p[1]), *p[2:]))
        except ValueError as exc:
            print(f"error: --init-param '{p[0]}': {exc}", file=_sys.stderr)
            _sys.exit(1)
    return out


def object_ref_capsule_prop(cfg: dict, component: str) -> dict:
    """The property row publishing *component*'s capsule, or ``{}``.

    gh-1234: :func:`resolve_object_ref` needs more of this row than its name --
    it needs to know *what the published pointer is* -- so the lookup returns
    the declaration rather than one field of it, and
    :func:`object_ref_capsule` reads the name back out of it. One walk over
    ``properties``, not two that could disagree about which row wins when a
    component declares more than one capsule.
    """
    for prop in properties(cfg, component):
        if prop.get("capsule"):
            return dict(prop)
    return {}


def object_ref_capsule(cfg: dict, component: str) -> str:
    """The capsule name *component* publishes, or ``""`` if it publishes none.

    A component publishes a capsule by declaring a property with a ``capsule``
    key (gh-788 gap 4) -- ``jm property --type capsule --capsule <name>``. That
    declared string is the SSOT for the name, which is why this reads it rather
    than deriving one from the component id: an ``object`` reference that
    derived its own name would be a second opinion about a string the producer
    already owns, and the two would drift the first time either changed.
    """
    return str(object_ref_capsule_prop(cfg, component).get("capsule") or "")


def object_ref_classes(cfg: dict, component: str) -> list[str]:
    """Every Python class *component* generates: its own, then its views.

    A view (gh-504) is a second class over the SAME C core, so it is a legal
    target of an ``object`` reference and resolves to the same capsule. That
    is not a detail: doppler's motivating case names ``FrameDesc``, which is a
    view of ``frame`` rather than a component of its own, so a resolver that
    only knew component class names would reject the one reference the feature
    was written for.
    """
    own = resolved_class_name(cfg, component)
    out = [own]
    for view in views(cfg, component):
        cls = view.get("class_name")
        if cls and cls not in out:
            out.append(str(cls))
    return out


def object_ref_import(cfg: dict, ref: str) -> str:
    """The ``.pyi`` import line for an ``object`` reference, or ``""``.

    A stub that names ``FrameDesc`` without importing it names an undefined
    symbol, so the annotation gh-1224 adds is only half a stub without this.

    Where the class lives depends on how its component was built, which is why
    this asks the manifest rather than assuming: a **module** object is
    imported from the module's dotted path (``from .wfm import FrameDesc``,
    and ``from .dsp.filters import Fir`` for a nested id), while a
    **standalone** object has its own ``.so`` named for the component
    (``from .frame import FrameDesc``). Getting that wrong is not a soft
    failure -- it is an import error in every consumer's type-check.

    A module's package is :func:`module_package_resolved`'s, for a handle and
    an object module alike: the object branch read the module id's path, so
    a module declaring ``package`` was imported from a module that does not
    hold the class (gh-2054).
    """
    from ._docstring import class_import_path

    # gh-3003: the producer's declarations, wherever a replay has got to.
    cfg = declared_manifest(cfg)
    comp, _, _cls = ref.partition(".")
    leaf = ""
    if comp in components(cfg):
        cls = resolve_object_ref(cfg, ref)[3]
        home = module_of(cfg, comp)
        if not home:
            return f"from .{comp} import {cls}"
    elif module_kind(cfg, comp) in _MODULE_REF_KINDS:
        # gh-1227: a handle module's class lives in the module's own
        # package, the one its own `.pyi` lands in.
        kind = module_kind(cfg, comp)
        cls = _MODULE_REF_KINDS[kind](cfg, ref)[3]
        home = comp
        if kind == "composer":
            # gh-2354: a composer's class is in `<package>/<leaf>.pyi`, and
            # nothing re-exports it from the package (its directory has no
            # `__init__.py`), so the import names the file that holds it:
            # `from .playlist.playlist import Mix`, not `.playlist`.
            leaf = module_paths(comp).leaf
    else:
        return ""
    where = class_import_path("", module_package_resolved(cfg, home))
    if leaf:
        where = f"{where}.{leaf}" if where else leaf
    return f"from .{where} import {cls}"


def resolve_handle_object_ref(cfg: dict, ref: str) -> tuple:
    """Resolve an ``object`` reference naming a ``kind = "handle"`` module.

    gh-1227. gh-794 exists precisely so a handle can hand its pointer to
    another module -- its own docstring calls the handle "the shape most likely
    to be on the giving end" and "the only one that could not give one" before
    that change. gh-1224 then taught jm to *name* a producer, and named only
    components, so the one kind built to be borrowed from was the one kind a
    consumer could not name.

    Returns the same ``(ctype, capsule_name, header, class_name)`` the object
    resolver does, and every slot is **read** rather than derived, which is
    what gh-1234 established the hard way:

    ==============  ==========================================================
    ``ctype``       ``<handle_type> *`` -- the generated struct stores exactly
                    ``{htype} *h`` and the capsule lends ``self->h``, so the
                    published pointer's type IS the declared `handle_type`.
    ``capsule``     :func:`published_capsule` -- the `capsule` key, or the
                    `capsule_name` a capsule module already spells it with.
    ``header``      :func:`handle_header` -- the module's own `header`.
    ``class_name``  :func:`handle_type_name` -- the generated CPython type.
    ==============  ==========================================================

    Contrast the object side, where the C type is still inferred from the
    component id because an object producer has no way to declare one
    (gh-1235). A handle has carried that declaration since gh-306, so this
    resolver is the better-founded of the two -- and when gh-1235 lands, the
    object side becomes this shape rather than the reverse.

    A handle generates exactly one class, so ``<module>.<Class>`` is accepted
    only when the class matches; there is no view to select between.
    """
    mod, _, cls = ref.partition(".")
    tname = handle_type_name(cfg, mod)
    if cls and cls != tname:
        raise ValueError(
            f"init_param object = '{ref}': handle module '{mod}' generates "
            f"the class '{tname}', not '{cls}'. A handle generates one type, "
            f"so the '.{cls}' suffix can only ever name it."
        )
    capsule = published_capsule(cfg, mod)
    if not capsule:
        raise ValueError(
            f"init_param object = '{ref}': handle module '{mod}' publishes "
            f"no capsule, so there is no ABI-safe way to hand its pointer to "
            f"another module. Declare one on the module table:\n"
            f'    [module.{mod}]\n    capsule = "<name>"'
        )
    htype = handle_type(cfg, mod)
    if not htype:
        # `handle_type` falls back to `<backing>_t`, so an empty answer means
        # the module declares neither -- and then nothing knows what the
        # capsule carries. Refusing beats emitting ` *` into a prototype.
        raise ValueError(
            f"init_param object = '{ref}': handle module '{mod}' declares "
            f"neither `handle_type` nor `backing`, so jm cannot name the "
            f"pointer its capsule lends."
        )
    return (f"{htype} *", capsule, handle_header_resolved(cfg, mod), tname)


def resolve_composer_object_ref(cfg: dict, ref: str) -> tuple:
    """Resolve an ``object`` reference naming a ``kind = "composer"`` module.

    gh-2354. gh-2346 let a composer publish a ``_capsule`` and a consumer
    METHOD param take it; the other consuming path, an ``init_param`` with
    ``object = "<composer>"``, could not name one -- the resolver knew
    components, views and handles, and refused a composer as 'not a valid
    target'. Same sugar over the capsule triangle, so the consumer is written
    the way a handle's is, and the ``.pyi`` and the constructor agree with the
    producer by construction.

    Returns the same ``(ctype, capsule_name, header, class_name)``, every slot
    **read** from the module's own declarations (gh-1234):

    ==============  ==========================================================
    ``ctype``       ``<stem>_state_t *`` -- what the composer's capsule lends
                    (``self->state``); ``<stem>`` is the ``backing``'s C stem,
                    through :func:`~just_makeit._csym.backing_stem`, so a
                    ``c_prefix`` moves it with the producer.
    ``capsule``     :func:`published_capsule`.
    ``header``      the backing's core header, the one the composer's own
                    binding includes.
    ``class_name``  the composer type (``oo.composer_type_name``, default
                    ``Composer``).
    ==============  ==========================================================

    A composer generates one class here, so ``<module>.<Class>`` is accepted
    only when the class matches. The consumer needs nothing to keep the
    composer alive: a constructor's borrowed pointer already holds a strong
    reference to the Python owner (gh-790), the ``retain`` of a method param.
    """
    mod, _, cls = ref.partition(".")
    tname = composer_oo(cfg, mod).get("composer_type_name", "Composer")
    if cls and cls != tname:
        raise Refusal(
            f"init_param object = '{ref}': composer module '{mod}' "
            f"generates the class '{tname}', not '{cls}'. Name the module "
            f"alone, or '{mod}.{tname}'."
        )
    capsule = published_capsule(cfg, mod)
    if not capsule:
        raise Refusal(
            f"init_param object = '{ref}': composer module '{mod}' publishes "
            f"no capsule, so there is no ABI-safe way to hand its state to "
            f"another module. Declare one on the module table:\n"
            f'    [module.{mod}]\n    capsule = "<name>"'
        )
    backing = capsule_backing(cfg, mod)
    if not backing:
        raise Refusal(
            f"init_param object = '{ref}': composer module '{mod}' declares "
            f"no `backing`, so jm cannot name the state its capsule lends."
        )
    from . import _csym

    return (
        f"{_csym.backing_stem(cfg, backing)}_state_t *",
        capsule,
        INC.core_include(backing, cfg),
        tname,
    )


#: The module kinds an ``object`` reference may name, each with its resolver:
#: a module that is built to be borrowed from. One table, read by
#: :func:`resolve_object_ref` and :func:`object_ref_import`, so a kind cannot
#: be resolvable and not importable (or the reverse); a new kind is a row here
#: and, if its class lives somewhere else, a branch in the importer.
_MODULE_REF_KINDS = {
    "handle": resolve_handle_object_ref,
    "composer": resolve_composer_object_ref,
}


def resolve_object_ref(cfg: dict, ref: str) -> tuple:
    """Resolve an init-param ``object = "<comp>"`` / ``"<comp>.<Class>"``.

    Returns ``(ctype, capsule_name, header, class_name)`` -- everything the
    existing capsule init-param path (gh-790) needs, derived from the
    referenced component's own declarations.

    This is deliberately **sugar over the capsule triangle**, not a second way
    to cross a module boundary. Two generated objects could already be wired
    constructor-to-constructor -- ``tests/test_gh790_capsule_init_param.py``
    builds a real project and runs ``Capture(t)`` over two separate ``.so``
    files -- but only by naming the same capsule string at both ends, with a
    ``.pyi`` that said ``object`` and nothing checking the two agreed. What was
    missing was the *declaration*, not the capability.

    Reading the pointer out of the referenced object's struct directly, which
    is the obvious alternative, would require its ``<Ref>Object`` layout in a
    second ``.so`` that was compiled separately and possibly by a different jm.
    That is the ABI hazard the capsule exists to avoid, so the sugar resolves
    *to* the capsule rather than around it.

    Raises ``ValueError`` naming the fix for every way the reference can fail:
    an unknown component, an unknown class, or a producer publishing no
    capsule at all.

    The one check of a reference, for the command that declares it (``jm
    object``, ``jm view``) and for ``apply`` and ``status`` alike. gh-3003:
    it reads :func:`declared_manifest`, so a producer declared after its
    consumer answers the same as one declared before.
    """
    cfg = declared_manifest(cfg)
    comp, _, cls = ref.partition(".")
    known = components(cfg)
    if comp not in known:
        # gh-1227: a declared MODULE is not an undeclared component. Reporting
        # it as one sent the reader to check a spelling that was already
        # right, against a list that could not contain the answer no matter
        # what they typed -- a confidently wrong diagnosis, which costs more
        # than the missing feature it stands in front of. Say what the name
        # IS before saying what it is not.
        if comp in modules(cfg):
            kind = module_kind(cfg, comp)
            # gh-1227: a handle IS a valid target now. It publishes its
            # capsule through gh-794's module-level key rather than a
            # property, and it declares the pointer's type, so it resolves on
            # better evidence than the object path does.
            if kind in _MODULE_REF_KINDS:
                return _MODULE_REF_KINDS[kind](cfg, ref)
            if kind:
                raise ValueError(
                    f"init_param object = '{ref}': '{comp}' is a declared "
                    f'kind = "{kind}" module, not a component. An `object` '
                    f"reference names a component, one of its views, a "
                    f'kind = "handle" module or a kind = "composer" module; '
                    f"a {kind} module is not a valid target. A capsule "
                    f"module's own pointer can still be named the gh-790 "
                    f"way, with `capsule` and `header` written out."
                )
            raise ValueError(
                f"init_param object = '{ref}': '{comp}' is a declared "
                f"module, not a component -- a module is a container. Name "
                f"one of the objects in it: "
                f"{', '.join(module_objects(cfg, comp)) or '(it has none)'}."
            )
        names = ", ".join(sorted(known)) or "(none declared)"
        raise ValueError(
            f"init_param object = '{ref}' references an undeclared "
            f"component '{comp}'; declared components: {names}"
        )
    classes = object_ref_classes(cfg, comp)
    if not cls:
        cls = classes[0]
    elif cls not in classes:
        raise ValueError(
            f"init_param object = '{ref}': component '{comp}' generates no "
            f"class '{cls}'; it generates: {', '.join(classes)}"
        )
    prop = object_ref_capsule_prop(cfg, comp)
    capsule = str(prop.get("capsule") or "")
    if not capsule:
        raise ValueError(
            f"init_param object = '{ref}': component '{comp}' publishes no "
            f"capsule, so there is no ABI-safe way to hand its pointer to "
            f"another module. Declare one on '{comp}' first:\n"
            f"    jm property {comp} _capsule --type capsule "
            f"--capsule <name>"
        )
    # gh-1234. The capsule NAME is read from the producer; the C type it points
    # at was derived here, from the component id, and only the default producer
    # makes that true. A `type = "capsule"` property publishes
    # `expr or "self->handle"`, and `self->handle` is the object's
    # `<comp>_state_t *` -- so an `expr` reaching a member publishes something
    # else entirely while this went on saying `<comp>_state_t *`. The consumer's
    # `create()` was then generated taking a type the capsule does not carry:
    # a silent confusion across exactly the ABI boundary the capsule triangle
    # exists to protect.
    #
    # A producer cannot yet SAY what its pointer is (gh-1235 -- `ctype` is
    # already a synonym for `type` on a property, so it cannot be borrowed for
    # a second question). Until it can, refusing is the only honest answer:
    # the gh-790 spelling still writes the type out by hand and is unaffected.
    # gh-1235: the producer can now SAY what its pointer is, so this is read
    # like the name beside it rather than inferred. That closes gh-1234's
    # refusal on its own terms: the type was never unknowable, only undeclared.
    declared = str(prop.get("capsule_type") or "").strip()
    if declared:
        return (declared, capsule, INC.core_include(comp, cfg), cls)
    # gh-1591: the producer's state type derives from its C symbol stem.
    from . import _csym

    _csym_state = f"{_csym.stem(cfg, comp)}_state_t *"
    expr = str(prop.get("expr") or "").strip()
    if expr and expr != "self->handle":
        raise ValueError(
            f"init_param object = '{ref}': component '{comp}' publishes its "
            f'capsule over `expr = "{expr}"`, so the pointer it carries is '
            f"not the object's `{_csym_state}` and jm cannot know what it "
            f"is. Say so on the producer (gh-1235):\n"
            f"    jm property {comp} {prop.get('name', '_capsule')} "
            f"--type capsule --capsule {capsule} "
            f"--capsule-type '<the C type> *'\n"
            f"or name the type at the consumer, the gh-790 way:\n"
            f"    --init-param '<name>:<the C type> *:capsule:{capsule}"
            f":<header>'"
        )
    return (_csym_state, capsule, INC.core_include(comp, cfg), cls)


def enum_doc_key(ptype: str) -> str:
    """The `enum_choice_docs` key for a parameter type: its choices only.

    >>> enum_doc_key("string_enum:auto=X_AUTO,f32=X_F32")
    'string_enum:auto,f32'
    """
    from ._types import string_enum_choices

    return "string_enum:" + ",".join(string_enum_choices(ptype))


def enum_choice_docs(
    cfg: dict, doc_blocks: "dict | None"
) -> "dict[str, list[tuple[str, str]]]":
    """``{resolved string_enum spec: [(choice, doc), …]}`` (gh-901).

    ``extract_member_docs`` has always parsed trailing enum-value docs —
    ``FIR_LOW = 0,  ///< Lowpass.`` — and they reached nothing, because a
    ``string_enum``'s choices are Python strings that need not correspond to a
    C enum at all. Nothing connected ``"low"`` to ``FIR_LOW``.

    **The mapping is declared, never guessed.** An ``[[enum]]`` may carry an
    ``enumerators`` list parallel to ``values``:

    .. code-block:: toml

        [[enum]]
        name = "fir_kind"
        values      = ["low",     "high",     "band"]
        enumerators = ["FIR_LOW", "FIR_HIGH", "FIR_BAND"]

    Inferring it by stripping a common prefix was the obvious alternative and
    is the one thing gh-901 rules out: ``"low"`` could mean ``FIR_LOW``,
    ``FIR_LOWPASS`` or ``LOW``, and a wrong guess attaches confident prose to
    the wrong value — worse than no documentation, and invisible in review.

    Keyed by the **resolved** spec, because that is all a parameter's type
    carries by the time any doc face sees it (`resolve_enum_type` expands
    ``enum:fir_kind`` to ``string_enum:low,high,band`` and the name is gone).
    The value list is the enum's identity, so the match is exact.

    Two enums with identical values collide on that key, and such a pair is
    skipped rather than resolved first-wins: they are indistinguishable here
    by construction, so picking one would be the same guess this function
    exists to avoid.

    Parameters
    ----------
    cfg : dict
        The manifest.
    doc_blocks : dict or None
        The sacred header's parsed blocks, carrying member docs under
        `_docstring.member_doc_key`.

    Returns
    -------
    dict
        Empty when no ``[[enum]]`` declares ``enumerators`` or the header
        documents none of them — which is every project that has not opted in.
    """
    from ._docstring import member_doc

    out: dict[str, list[tuple[str, str]]] = {}
    seen: set[str] = set()
    for e in cfg.get("enum", []):
        values = list(e.get("values", []))
        enumerators = list(e.get("enumerators", []))
        if not values or not enumerators:
            continue
        # Keyed by the CHOICES alone: the constants (gh-1450) are what the
        # binding hands C, not what a reader is told, and an inline
        # `string_enum:` with the same choices documents the same way. A
        # lookup normalises its key with `enum_doc_key`.
        spec = enum_doc_key("string_enum:" + ",".join(values))
        if spec in seen:
            out.pop(spec, None)
            continue
        seen.add(spec)
        pairs = [
            (v, member_doc(doc_blocks, en))
            for v, en in zip(values, enumerators)
        ]
        if any(doc for _v, doc in pairs):
            out[spec] = pairs
    return out


class FindPackage(NamedTuple):
    """One ``[project] find_packages`` entry, as both faces need it.

    ``name`` is the CMake package: ``find_package()`` in the root and
    ``find_dependency()`` in the installed config. The other two are what
    the installed ``.pc`` needs and cannot derive, because a CMake package
    name maps to no pkg-config module name (``PNG`` is ``libpng``, ``CURL``
    is ``libcurl``, ``Threads`` has none). ``pc(5)`` gives the two cases:
    a dependency that ships a ``.pc`` goes to ``Requires.private``
    (*pkg_config*), and one that does not goes to ``Libs.private``
    (*libs_private*). A bare string entry carries neither (gh-1576).

    *cflags* is the compile half of the no-``.pc`` case (gh-1579): pc(5) has
    no ``Cflags.private``, so a dependency whose header a jm header includes
    puts its include flags in the ``.pc``'s own ``Cflags``.
    """

    name: str
    pkg_config: str = ""
    libs_private: str = ""
    cflags: str = ""


#: The keys a table entry of ``find_packages`` may carry.
_FIND_PACKAGE_KEYS = ("name", "pkg_config", "libs_private", "cflags")


def find_package_entries(cfg: dict) -> "list[FindPackage]":
    """``[project] find_packages``, each entry as a :class:`FindPackage`.

    An entry is a CMake package name, or a table naming it with what the
    installed ``.pc`` should say about it:

    .. code-block:: toml

        [project]
        find_packages = [
            "Fftw3",
            { name = "Doppler", pkg_config = "doppler" },
            { name = "Threads", libs_private = "-pthread" },
            { name = "Hdr", cflags = "-I/opt/hdr/include" },
        ]

    A malformed entry is refused rather than skipped: dropping it would
    drop the ``find_package()`` line too, and the project would fail at
    configure on a dependency the manifest plainly declares.

    Examples
    --------
    >>> find_package_entries({"project": {"find_packages": [
    ...     "A", {"name": "B", "pkg_config": "b"}]}})
    [FindPackage(name='A', pkg_config='', libs_private='', cflags=''), \
FindPackage(name='B', pkg_config='b', libs_private='', cflags='')]
    """
    v = cfg.get("project", {}).get("find_packages", [])
    if not isinstance(v, (list, tuple)):
        return []
    out: list[FindPackage] = []
    errors: list[str] = []
    for entry in v:
        if isinstance(entry, str) and entry:
            out.append(FindPackage(entry))
            continue
        if not isinstance(entry, dict):
            errors.append(
                f"[project] find_packages entry {entry!r} is neither a"
                " package name nor a table"
            )
            continue
        unknown = sorted(set(entry) - set(_FIND_PACKAGE_KEYS))
        if unknown:
            errors.append(
                f"[project] find_packages entry {entry!r}: unknown key(s)"
                f" {', '.join(unknown)} (allowed: "
                f"{', '.join(_FIND_PACKAGE_KEYS)})"
            )
            continue
        bad = [
            k
            for k in _FIND_PACKAGE_KEYS
            if k in entry and not (isinstance(entry[k], str) and entry[k])
        ]
        if "name" not in entry or bad:
            errors.append(
                f"[project] find_packages entry {entry!r} needs a `name`,"
                " and every key must be a non-empty string"
            )
            continue
        out.append(
            FindPackage(
                entry["name"],
                entry.get("pkg_config", ""),
                entry.get("libs_private", ""),
                entry.get("cflags", ""),
            )
        )
    if errors:
        _refuse(errors)
    return out


def find_packages(cfg: dict) -> list[str]:
    """The CMake package names declared under ``[project] find_packages``.

    Each is emitted as ``find_package(X REQUIRED)`` inside the
    ``# ── External deps`` sentinel block in the top CMakeLists.txt,
    maintained by ``jm apply``, and ``find_dependency(X)`` in the installed
    config. An entry may be a table; see :func:`find_package_entries`.
    """
    return [e.name for e in find_package_entries(cfg)]


class PkgModule(NamedTuple):
    """One ``[project] pkg_modules`` entry: a module and its version bound.

    An entry is written the way pc(5) writes a ``Requires`` item -- a module
    name, optionally followed by one of ``=``, ``<``, ``>``, ``<=``, ``>=``
    and a version (``"zlib >= 1.2"``). Each face needs a different spelling
    of it, and before gh-1578 every face got the raw string: the variable
    prefix became ``ZLIB >= 1.2`` and ``pkg_check_modules`` read ``>=`` as a
    module name, so configure failed.

    Examples
    --------
    >>> m = PkgModule("zlib", ">=", "1.2")
    >>> m.prefix, m.cmake_spec, m.pc_spec
    ('ZLIB', 'zlib>=1.2', 'zlib >= 1.2')
    >>> PkgModule("fftw3f").cmake_spec
    'fftw3f'
    """

    name: str
    op: str = ""
    version: str = ""

    @property
    def prefix(self) -> str:
        """The ``pkg_check_modules`` prefix: ``PkgConfig::<prefix>``."""
        return self.name.upper()

    @property
    def cmake_spec(self) -> str:
        """The module spec ``pkg_check_modules`` parses (no spaces)."""
        return f"{self.name}{self.op}{self.version}"

    @property
    def pc_spec(self) -> str:
        """The ``Requires.private`` item, spelled as pc(5) spells it."""
        if not self.op:
            return self.name
        return f"{self.name} {self.op} {self.version}"


#: A module name, then optionally a pc(5) comparison and a version. The
#: operators are the five pc(5) and FindPkgConfig both accept; `<=`/`>=`
#: come before `<`/`>`/`=` so the alternation takes the longer one.
_PKG_MODULE_RE = _re.compile(
    r"^\s*([A-Za-z0-9_][A-Za-z0-9_.+-]*)"
    r"(?:\s*(<=|>=|=|<|>)\s*([A-Za-z0-9_][A-Za-z0-9_.+~-]*))?\s*$"
)


def pkg_module_entries(cfg: dict) -> "list[PkgModule]":
    """``[project] pkg_modules``, each entry as a :class:`PkgModule`.

    The one reader of the key: the ``pkg_check_modules`` lines in the root
    and the installed config, and the ``.pc``'s ``Requires.private``, all
    render from these. An entry that does not parse is refused -- the same
    reasoning as :func:`find_package_entries`: a dropped entry is a
    dependency the build then fails on, far from the manifest.

    .. code-block:: toml

        [project]
        pkg_modules = ["fftw3f", "zlib >= 1.2"]

    Examples
    --------
    >>> pkg_module_entries({"project": {"pkg_modules": [
    ...     "fftw3f", "zlib >= 1.2", "gtk+-3.0<4"]}})
    [PkgModule(name='fftw3f', op='', version=''), \
PkgModule(name='zlib', op='>=', version='1.2'), \
PkgModule(name='gtk+-3.0', op='<', version='4')]
    """
    v = cfg.get("project", {}).get("pkg_modules", [])
    if not isinstance(v, (list, tuple)):
        return []
    out: list[PkgModule] = []
    errors: list[str] = []
    for entry in v:
        m = _PKG_MODULE_RE.match(entry) if isinstance(entry, str) else None
        if m is None:
            errors.append(
                f"[project] pkg_modules entry {entry!r} is not a pkg-config"
                " module name, optionally followed by one of = < > <= >= and"
                ' a version (e.g. "zlib >= 1.2")'
            )
            continue
        out.append(PkgModule(m.group(1), m.group(2) or "", m.group(3) or ""))
    if errors:
        _refuse(errors)
    return out


def pkg_modules(cfg: dict) -> list[str]:
    """The pkg-config module NAMES declared under ``[project] pkg_modules``.

    Each name X is emitted as
    ``pkg_check_modules(X_upper REQUIRED IMPORTED_TARGET X)`` inside the
    ``# ── External deps`` block, maintained by ``jm apply``.  The
    resulting imported target is ``PkgConfig::X_UPPER``.  An entry may carry
    a version bound; see :func:`pkg_module_entries`.  Declare in TOML as:

    .. code-block:: toml

        [project]
        pkg_modules = ["doppler"]
    """
    return [e.name for e in pkg_module_entries(cfg)]


def _project_list(cfg: dict, key: str) -> list:
    v = cfg.get("project", {}).get(key, [])
    return list(v) if isinstance(v, (list, tuple)) else [v]


#: A C preprocessor definition: an identifier, optionally ``=value``.
_DEFINE_RE = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(=\S*)?$")


class Library(NamedTuple):
    """One ``[project.libraries.<name>]`` table: an ADDITIONAL installed
    library beside ``lib<pkg>`` (gh-1600).

    ``target`` is the internal CMake stem -- ``<pkg>_<name>``, so the targets
    are ``<pkg>_<name>_lib`` / ``_lib_static``, the file is
    ``lib<pkg>_<name>`` and the ``.pc`` is ``<pkg>_<name>.pc``; ``name`` is
    the exported one, ``<pkg>::<name>`` (gh-1581's convention).
    """

    name: str
    target: str
    cores: "tuple[str, ...]"
    description: str
    platforms: "tuple[str, ...] | None"


_LIBRARY_KEYS = ("cores", "description", "platforms")


def project_libraries(cfg: dict) -> "list[Library]":
    """``[project.libraries.<name>]``, validated (gh-1600).

    Refused, all at once, when a table could not be built as declared: a name
    that is not a C identifier, ``static`` (the exported names would collide
    with ``<pkg>::<pkg>-static``'s pattern) or the package's own name; an
    unknown key; ``cores`` empty, not a list of names, or naming one core
    twice; a core claimed by two libraries -- a consumer linking both
    statically would get its symbols twice; bad ``platforms``. That each core
    is declared, and not also folded into ``lib<pkg>``, needs the tree, so
    `apply` checks it (:func:`_libwiring.library_tree_errors`).

    >>> [l.target for l in project_libraries({"project": {"name": "p",
    ...     "libraries": {"stream": {"cores": ["s_obj"]}}}})]
    ['p_stream']
    """
    from . import _modplatforms

    pkg = project_name(cfg)
    raw = (cfg.get("project") or {}).get("libraries") or {}
    out: "list[Library]" = []
    errors: "list[str]" = []
    owner: "dict[str, str]" = {}
    if not isinstance(raw, dict):
        _refuse(
            ["[project] libraries must be tables: [project.libraries.<name>]"]
        )
    for name, table in raw.items():
        where = f"[project.libraries.{name}]"
        if not isinstance(table, dict):
            errors.append(f"{where} must be a table")
            continue
        if not _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            errors.append(f"{where}: the name must be a C identifier")
        if name in ("static", pkg):
            errors.append(
                f"{where}: `{name}` would collide with lib{pkg}'s own"
                f" exported names ({pkg}::{pkg}, {pkg}::{pkg}-static)"
            )
        for key in table:
            if key not in _LIBRARY_KEYS:
                errors.append(
                    f"{where}: unknown key `{key}` (known: "
                    + ", ".join(_LIBRARY_KEYS)
                    + ")"
                )
        cores = table.get("cores")
        if (
            not isinstance(cores, list)
            or not cores
            or not all(
                isinstance(c, str) and _re.fullmatch(r"\w+", c) for c in cores
            )
        ):
            errors.append(
                f"{where}: cores must list the OBJECT libraries it folds in,"
                ' by target name, e.g. cores = ["stream_core_obj"]'
            )
            cores = []
        for c in {c for c in cores if cores.count(c) > 1}:
            errors.append(f"{where}: core `{c}` is listed twice")
        for c in dict.fromkeys(cores):
            if c in owner:
                errors.append(
                    f"{where}: core `{c}` is already in"
                    f" [project.libraries.{owner[c]}]; a core belongs to one"
                    " library, or a consumer linking both gets it twice"
                )
            owner.setdefault(c, name)
        if "\n" in str(table.get("description") or ""):
            errors.append(
                f"{where}: description must be one line (it is the .pc's"
                " Description: field)"
            )
        if "platforms" in table:
            errors += _modplatforms.list_errors(where, table["platforms"])
        out.append(
            Library(
                name,
                f"{pkg}_{name}",
                tuple(dict.fromkeys(cores)),
                str(table.get("description") or f"{pkg} {name}"),
                _modplatforms.canonical(table.get("platforms")),
            )
        )
    if errors:
        _refuse(errors)
    return out


def public_link_libs(cfg: dict) -> list[str]:
    """``[project] public_link_libs``: link flags a CONSUMER needs (gh-1599).

    For a library whose installed headers call into a library that has no
    package of its own -- an inline function or a header-only helper
    calling pthread (``-lpthread``, ``-pthread``), ``dlopen`` (``-ldl``).
    Each entry reaches every face spelled as written: the project's own
    executables and extensions, both combined libraries' PUBLIC link (so
    the exported targets carry it) and the installed ``.pc``'s ``Libs:`` --
    public, not ``Libs.private``, for the gh-1452 reason ``-lm`` is: the
    consumer's own object calls it.

    An entry is one linker flag, starting with ``-``: the spelling CMake and
    pkg-config both read the same. A bare name is refused (write
    ``-l<name>``: CMake looks a bare word up as a target first, gh-1305),
    and so is a CMake target (``Threads::Threads``), which is a package
    dependency and belongs in ``[project] find_packages``.

    >>> public_link_libs({"project": {"public_link_libs": ["-lpthread"]}})
    ['-lpthread']
    """
    out: list[str] = []
    errors: list[str] = []
    for e in _project_list(cfg, "public_link_libs"):
        if not isinstance(e, str) or not e.strip():
            errors.append(
                f"[project] public_link_libs entry {e!r} is not a link flag"
            )
        elif "::" in e:
            errors.append(
                f"[project] public_link_libs entry {e!r} is a CMake target:"
                " a package dependency belongs in [project] find_packages"
            )
        elif not e.startswith("-") or any(c.isspace() for c in e):
            errors.append(
                f"[project] public_link_libs entry {e!r} is not one linker"
                f" flag -- write `-l{e.strip()}` (CMake looks a bare name up"
                " as a target first)"
            )
        else:
            out.append(e)
    if errors:
        _refuse(errors)
    return out


_C_PREFIX_RE = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*[A-Za-z0-9]$|^[A-Za-z]$")


def c_prefix(cfg: dict) -> "str | None":
    """``[project] c_prefix``: the namespace every C symbol jm DERIVES from
    a name carries (gh-1591), or None when the project declares none.

    A C identifier, written without the joining underscore (``"dp"``, not
    ``"dp_"``). Read here and consumed only by :func:`_csym.stem`. What
    moves: the functions jm derives (``<comp>_create``, a method's
    ``<comp>_<name>``, a module function), the ``<comp>_state_t`` type, and
    jm's own include guards and ``process_global`` defines. What does not:
    anything the author named -- a manifest ``fn =`` / ``create_fn`` /
    ``type_name`` / ``record_dtype``, and the author's own macros in the
    sacred ``_core.h`` (doppler's ``ACC_F32_STATE_MAGIC``) -- nor the Python
    names, nor the file names.

    >>> c_prefix({"project": {"c_prefix": "dp"}}), c_prefix({"project": {}})
    ('dp', None)
    """
    raw = (cfg.get("project") or {}).get("c_prefix")
    if raw is None:
        return None
    if not isinstance(raw, str) or not _C_PREFIX_RE.match(raw):
        _refuse(
            [
                f"[project] c_prefix {raw!r} is not a C identifier -- write "
                'it without the joining underscore, e.g. c_prefix = "dp"'
            ]
        )
    return raw


def public_defines(cfg: dict) -> list[str]:
    """``[project] public_defines``: definitions the installed headers need
    (gh-1599) -- a feature-test macro such as ``_GNU_SOURCE`` that must be
    set before libc is first included, or a header does not compile.

    Each reaches the project's own compile (its cores, tests, benchmarks and
    extensions), both combined libraries' PUBLIC definitions (so the
    exported targets carry it) and the installed ``.pc``'s ``Cflags:`` as
    ``-D<def>``. An entry is a C identifier, optionally ``=value``, written
    without ``-D``.

    >>> public_defines({"project": {"public_defines": ["_GNU_SOURCE", "N=2"]}})
    ['_GNU_SOURCE', 'N=2']
    """
    out: list[str] = []
    errors: list[str] = []
    for e in _project_list(cfg, "public_defines"):
        if isinstance(e, str) and _DEFINE_RE.match(e):
            out.append(e)
        else:
            errors.append(
                f"[project] public_defines entry {e!r} is not a C definition"
                " -- an identifier, optionally `=value`, without `-D`"
            )
    if errors:
        _refuse(errors)
    return out


def component_link_entries(cfg: dict, component: str) -> list:
    """Raw ``[<component>] extra_link_libs`` entries: names and
    ``{name, test_only}`` tables, as :func:`module_link_entries`."""
    v = cfg.get(component, {}).get("extra_link_libs", [])
    return list(v) if isinstance(v, (list, tuple)) else []


def component_extra_link_libs(cfg: dict, component: str) -> list[str]:
    """Return the extra link targets a component's shipped targets link.

    Counterpart to :func:`extra_link_libs` (modules), for the core, the
    extension and the combined libraries. Declare in TOML as:

    .. code-block:: toml

        [tone]
        extra_link_libs = ["PkgConfig::DOPPLER"]

    gh-2955: a ``test_only`` entry is not returned.
    """
    return dep_names(shipped_deps(component_link_entries(cfg, component)))


def test_only_libs(entries: list) -> "list[str]":
    """The names *entries* link into a C test and benchmark and nowhere else
    (gh-2955), by the reader ``depends_on`` has (:func:`shipped_deps`).

    >>> test_only_libs(["m", {"name": "t", "test_only": True}])
    ['t']
    """
    return dep_names(test_only_deps(entries))


def every_link_name(entries: list) -> "list[str]":
    """Every name *entries* holds, ``test_only`` ones included: what a C
    test and benchmark link, and nothing else.

    >>> every_link_name(["m", {"name": "t", "test_only": True}])
    ['m', 't']
    """
    return dep_names(entries)


def component_extra_include_dirs(cfg: dict, component: str) -> list[str]:
    """Return hand-declared extra include directories for a standalone component.

    Counterpart to :func:`component_extra_link_libs`.  Declare in TOML as:

    .. code-block:: toml

        [tone]
        extra_include_dirs = ["${DOPPLER_INCLUDE_DIR}"]
    """
    v = cfg.get(component, {}).get("extra_include_dirs", [])
    return list(v) if isinstance(v, (list, tuple)) else []


def _dep_name(d) -> str:
    """Name of a depends_on entry — a bare string or a ``{name, link}`` table."""
    return d["name"] if isinstance(d, dict) else d


def _dep_links(d) -> bool:
    """Whether a depends_on entry also owns the consuming target's link line."""
    return _truthy(d.get("link")) if isinstance(d, dict) else False


def _dep_test_only(d) -> bool:
    """Whether a depends_on entry exists only to link the component's C test.

    gh-537: ``depends_on`` is additive — a dependency lands on the component's
    core, its test and bench, *and* the shipped ``.so``. That is right for a
    real dependency, but a component whose C test round-trips through a sibling
    (doppler's reader writes the captures it then reads back) has to declare
    that sibling, which then ships inside the artifact. The cost is not the few
    KB: the manifest ends up asserting a dependency the shipped artifact does
    not have, and the manifest is meant to be the project's source of truth.

    ``{name = "wfm_writer", test_only = true}`` keeps the dependency on the test
    and bench link lines and off everything the artifact is built from.
    """
    return _truthy(d.get("test_only")) if isinstance(d, dict) else False


def shipped_deps(entries) -> list:
    """The raw ``depends_on`` entries the shipped artifact is built from.

    Every entry not marked ``test_only`` (gh-537). The one answer to "does
    this dependency ship", read by the core's PUBLIC link line, the
    ``link = true`` libraries and the ``#include`` jm writes into the public
    ``_core.h`` (gh-2954), so the three cannot disagree.

    >>> shipped_deps(["a", {"name": "b", "test_only": True}])
    ['a']
    """
    return [d for d in entries if not _dep_test_only(d)]


def test_only_deps(entries) -> list:
    """The raw entries :func:`shipped_deps` leaves out.

    >>> test_only_deps(["a", {"name": "b", "test_only": True}])
    [{'name': 'b', 'test_only': True}]
    """
    return [d for d in entries if _dep_test_only(d)]


def depends_on(cfg: dict, component: str) -> list[str]:
    """Return the transitive C OBJECT library deps for a component.

    Each name in the list gets a target_sources line emitted *before* the
    component's own target_sources in the root CMakeLists, so the combined
    library target sees all required object files. An entry may be a bare
    string (``"fir"``) or a ``{name = "fir", link = true}`` table (gh-225);
    this returns the names either way (header includes + aggregate-lib
    objects apply to both forms).

    gh-537: ``test_only`` entries are excluded here. This accessor feeds what
    the shipped artifact is built from — header includes and the aggregate
    library's objects — and a test-only dependency belongs in neither. Callers
    that build the *test/bench* link line take :func:`depends_on_raw` (or
    :func:`depends_test_cores`) instead, which keep them.
    """
    return dep_names(shipped_deps(depends_on_raw(cfg, component)))


def depends_on_raw(cfg: dict, component: str) -> list:
    """Raw depends_on entries — bare strings and/or ``{name, link}`` tables.

    Callers that must preserve the ``link`` flag (the replay/scaffold path that
    re-persists the manifest) take this; header/object-only callers take
    :func:`depends_on`, which flattens to names."""
    return list(cfg.get(component, {}).get("depends_on", []))


def dep_names(entries) -> list[str]:
    """Names from a raw depends_on list (each a string or ``{name, link}``)."""
    return [_dep_name(d) for d in entries]


def dep_link_libs(entries) -> list[str]:
    """``<name>_core`` link targets for raw entries marked ``link = true``.

    A ``{name = "fir", link = true}`` entry means jm owns the link: the
    dependency's ``<name>_core`` is added directly to the consuming target's
    ``target_link_libraries``, so its symbols resolve in the built ``.so``
    without a manual ``extra_link_libs`` + CMakeLists edit (gh-225). CMake does
    not pull a depends_on OBJECT lib's objects transitively into the final
    ``.so`` (see gh-160), so the link must be direct on the consuming target.
    Names are normalised to the ``<name>_core`` OBJECT-lib target."""
    out: list[str] = []
    # gh-537: a test_only entry never reaches a shipped target, even if it
    # also carries link = true — the two would be contradictory, and
    # silently honouring `link` is how the dependency ends up in the .so.
    for d in shipped_deps(entries):
        if _dep_links(d):
            name = _dep_name(d)
            out.append(name if name.endswith("_core") else f"{name}_core")
    return out


def depends_link_libs(cfg: dict, component: str) -> list[str]:
    """``<name>_core`` link targets for a component's ``link = true`` deps.

    The cfg-based convenience wrapper over :func:`dep_link_libs`; used where the
    component's manifest section is already present (module aggregation, apply
    header injection). Render paths that run *before* the section is persisted
    (``_init.run``) call :func:`dep_link_libs` on the depends_on param instead."""
    return dep_link_libs(depends_on_raw(cfg, component))


def transitive_dep_cores(
    cfg: dict, entries: list, link_only: bool = False
) -> list[str]:
    """Deduped, direct-first closure of ``<name>_core`` link targets reachable
    from *entries* over the ``depends_on`` graph (gh-280).

    CMake OBJECT libraries don't propagate their objects through transitive
    PUBLIC linking, so every core a `test_<obj>_core` / `bench_<obj>_core` (and
    the module ``.so``) ultimately pulls in must appear **directly** on its link
    line. Rather than make each object hand-list the full closure on its
    ``depends_on`` (redundant, and silently stale when a level is inserted), jm
    walks the graph and emits the closure itself — so an object declares only
    its *direct* deps.

    *entries* is a raw ``depends_on`` list (the consuming object need not be in
    *cfg* yet — `_init.run` renders before persisting); each dependency's own
    ``depends_on`` is read from *cfg* by stripping the ``_core`` suffix to its
    component key. ``link_only`` follows / emits only ``link = true`` edges (the
    ``.so`` and standalone paths); otherwise every ``depends_on`` edge counts
    (the module per-object paths, which link all declared cores). The walk is
    cycle-guarded via the dedupe set."""

    def _cores(ents):
        if link_only:
            return dep_link_libs(ents)
        return [
            (n[:-5] if n.endswith("_core") else n) + "_core"
            for n in dep_names(ents)
        ]

    out: list[str] = []
    seen: set[str] = set()
    # A dependency's OWN edges come from the complete graph during a replay
    # (gh-1549), where *cfg* holds only the components replayed so far.
    graph = declared_manifest(cfg)

    def _visit(ents):
        for core in _cores(ents):
            if core in seen:
                continue
            seen.add(core)
            out.append(core)
            # gh-2318: a dependency's own `test_only` edge links ITS C test
            # and nothing else, so the walk never follows one past the first
            # level. Followed, it put a sibling's test fixture on every
            # dependent's core PUBLIC link line, test and bench.
            _visit(shipped_deps(depends_on_raw(graph, core[:-5])))

    _visit(entries)
    return out


def test_only_dep_cores(cfg: dict, entries: list) -> "set[str]":
    """The cores *entries* reach only through a ``test_only`` edge (gh-537).

    What a component's C test and bench link and its core's PUBLIC link line
    must not: from there a core propagates into the Python extension and
    ships. It is the closure of every entry minus the closure of the shipped
    ones, so a core a test-only dependency itself depends on is test-only
    too (gh-2318), while one also reached through a real edge is not. The
    one answer for both places that build a core's PUBLIC line.
    """
    return set(transitive_dep_cores(cfg, entries)) - set(
        transitive_dep_cores(cfg, shipped_deps(entries))
    )


def array_args(cfg: dict, component: str) -> list[tuple[str, str]]:
    """Return declared array constructor args for component as [(name, dtype), ...]."""
    return [
        (a["name"], a.get("type") or a.get("dtype", ""))
        for a in cfg.get(component, {}).get("array_args", [])
    ]


def init_params(cfg: dict, component: str) -> list[tuple]:
    """Return --init-param entries as 12-tuples.

    ``(name, type, default, default_raw, real_type, real_create_fn, optional,
    create_fn, required, doc, capsule, header)``

    ``default_raw`` overrides the type's parse_zero for the raw C variable.
    ``real_type`` / ``real_create_fn`` enable dtype-dispatch: when the array
    arrives as the ``real_type`` numpy dtype, ``real_create_fn`` is called
    instead of the default ``<component>_create``.
    ``optional`` / ``create_fn`` enable optional-array dispatch: when the
    caller passes an array with elements, ``create_fn`` is called instead of
    ``<component>_create``; when it is omitted, ``None`` or empty (gh-2951),
    ``<component>_create`` is called without it.  ``required`` (gh-266) marks a *scalar* param
    mandatory: it parses as a positional before the PyArg ``|`` so omitting it
    raises ``TypeError`` at the call boundary instead of passing the type's
    zero through to a constructor that returns NULL.  ``doc`` is the optional
    manifest override for the constructor-parameter description; when empty the
    docstring generators fall back to the create function's ``@param`` and then
    a stub.  ``capsule`` / ``header`` (gh-790) make the param a foreign C
    pointer arriving as a named ``PyCapsule``: the object is constructed from
    a handle another module owns, and ``header`` is the include declaring that
    handle's type.  All fields default to ``""`` / ``False`` when absent.
    Callers may unpack defensively with ``param[:3]``.
    """
    return _project_init_params(
        cfg, cfg.get(component, {}).get("init_params", [])
    )


def _object_ref_slot(cfg: dict, p: dict, idx: int) -> str:
    """One field of an init-param's resolved ``object`` reference, or ``""``.

    Indexes :func:`resolve_object_ref`'s ``(ctype, capsule, header, class)``
    tuple. Returns ``""`` for a param carrying no ``object`` key, so it is safe
    to apply to every parameter the way ``resolve_enum_type`` is.
    """
    ref = p.get("object", "")
    if not ref:
        return ""
    if p.get("capsule"):
        raise ValueError(
            f"init_param '{p.get('name', '?')}': `object` and `capsule` "
            f"cannot both be declared -- `object = '{ref}'` derives the "
            f"capsule name from the referenced component, which is the "
            f"duplication it exists to remove. Drop the `capsule` key."
        )
    return str(resolve_object_ref(cfg, ref)[idx])


def _init_param_type(cfg: dict, p: dict) -> str:
    """The init-param's resolved C type.

    An ``object`` reference derives it (``<comp>_state_t *``), so `type` is
    not required beside one -- and a `type` given anyway still wins, the same
    per-key override `_source_generates` allows over its derived symbols.
    """
    declared = p.get("type", "")
    if declared:
        return resolve_enum_type(cfg, declared)
    derived = _object_ref_slot(cfg, p, 0)
    if derived:
        return derived
    # No `object` to derive from: restore the original KeyError, which names
    # the missing key far better than an empty type would fail downstream.
    return resolve_enum_type(cfg, p["type"])


def _project_init_params(cfg: dict, param_dicts: list[dict]) -> list[tuple]:
    """Project a list of init-param dicts to the 10-tuple form.

    Shared by `init_params` (the object path) and the view path (gh-504), so a
    view's own ``init_params`` becomes the same tuple shape ``make_state_ctx``
    already consumes.
    """
    return [
        (
            p["name"],
            _init_param_type(cfg, p),
            p.get("default", ""),
            p.get("default_raw", ""),
            p.get("real_type", ""),
            p.get("real_create_fn", ""),
            # gh-2705: a flag, so `optional = "false"` is false -- tested
            # for truth, the string turned array dispatch ON. Every reader
            # of slot 6 reads it from here; load refuses any other value.
            _truthy(p.get("optional", False)),
            p.get("create_fn", ""),
            # gh-2120: a flag too -- `required = "false"` tested for truth
            # made a defaulted param required. Slot 8's readers (`_stubs`,
            # `_docstring`, `_app`) take the bool from here.
            _truthy(p.get("required")),
            p.get("doc", ""),
            # gh-790: a capsule-typed init-param — the object is CONSTRUCTED
            # from a pointer another module published. `capsule` is the name
            # the capsule must carry; `header` is the include that declares
            # the pointed-to type, since it is not one jm knows.
            _object_ref_slot(cfg, p, 1) or p.get("capsule", ""),
            _object_ref_slot(cfg, p, 2) or p.get("header", ""),
            # gh-900: the C name of this array's length parameter,
            # which is emitted BEFORE the data pointer when set. gh-1097: a
            # LIST instead names a 2-D array's two extents, which are emitted
            # AFTER the pointer because that is where jm already puts them.
            p.get("derived", ""),
            # gh-1096: the C type the parameter is declared with, when that is
            # a typedef jm has no vocabulary for.
            p.get("c_type", ""),
            # gh-1105: a value for generated tests and doctests only. NOT a
            # default: the parameter stays required.
            p.get("example_value", ""),
            # gh-1224. TWO slots, because the declared form and the resolved
            # one are different values with different readers, and a single
            # slot standing in for both is how a key comes back wrong: slot 15
            # is what the author WROTE (persisted verbatim by
            # `init_param_tuple_to_dict`), slot 19 is the Python class it
            # RESOLVES to (read by the two `.pyi` producers). Every C-side
            # slot above is already filled by the same resolution, so the
            # generated C path is the shipped capsule one, unchanged.
            p.get("object", ""),
            # Slot 16 (gh-1756): text appended to an array param's refusal
            # of a str, read by `_coerce.str_hint`. Authored, so it sits with
            # the authored slots, ahead of the two resolved ones.
            p.get("str_hint", ""),
            # Slots 17 and 18 (gh-2004): gh-805 §C's array-shape keys, read
            # by `_coerce.array_rank` / `_coerce.elements_per_sample`. Each
            # authored slot's index is its key's in `_keys.INIT_PARAM_FIELDS`,
            # which is how `_coerce` finds them. "" when undeclared, like
            # every slot here; a `rank = 0` stays 0, which load refuses.
            p.get("rank", ""),
            p.get("elements_per_sample", ""),
            # Slot 19: the class an `object` reference resolves to.
            _object_ref_slot(cfg, p, 3),
            # Slot 20: the `.pyi` import for that class. Resolved HERE, with
            # the rest, because it is the last point that still has `cfg` --
            # `make_state_ctx` gets tuples, not the manifest, so a stub
            # producer could name the class but never find out where it lives.
            object_ref_import(cfg, p["object"]) if p.get("object") else "",
        )
        for p in param_dicts
    ]


def init_param_tuple_to_dict(p: tuple) -> dict:
    """Convert one parsed init-param tuple to its stored-manifest dict shape.

    Shared by `add_component` and the `jm view` generator so both persist an
    identical ``init_params`` record (gh-504). Accepts the 3-to-12-field
    tuples `parse_init_param_flag` and callers produce.
    """
    n, t, d = p[:3]
    rec: dict = {"name": n}
    # gh-1224: an `object` reference DERIVES the type, so writing one would
    # persist a resolution beside the declaration that produced it -- and on
    # the CLI path there is none to write anyway, because nothing has resolved
    # yet. `type` is omitted for that shape and only that shape.
    if not (len(p) > 15 and p[15]):
        rec["type"] = t
    if d:
        rec["default"] = d
    if len(p) > 3 and p[3]:
        rec["default_raw"] = p[3]
    if len(p) > 4 and p[4]:
        rec["real_type"] = p[4]
    if len(p) > 5 and p[5]:
        rec["real_create_fn"] = p[5]
    if len(p) > 6 and p[6]:
        rec["optional"] = True
    if len(p) > 7 and p[7]:
        rec["create_fn"] = p[7]
    if len(p) > 8 and p[8]:
        rec["required"] = True
    if len(p) > 9 and p[9]:
        rec["doc"] = p[9]
    # gh-790. Dropping these would round-trip a capsule param back as a
    # scalar of an unknown C type, which is a KeyError at the next render —
    # the same class of silent key loss gh-432 hit on the method-param path.
    if len(p) > 10 and p[10]:
        rec["capsule"] = p[10]
    if len(p) > 11 and p[11]:
        rec["header"] = p[11]
    # gh-1224. `object` is the DECLARED form; `capsule`/`header`/`type` above
    # are what it resolves to. Persisting the resolution instead would bake
    # the producer's capsule string back into the consumer -- re-creating by
    # round-trip exactly the duplication `object` removes.
    if len(p) > 15 and p[15]:
        rec["object"] = p[15]
        # The resolution is derived state; re-persisting it would bake the
        # producer's capsule string and header back into the consumer.
        rec.pop("capsule", None)
        rec.pop("header", None)
    # gh-900. Same reasoning as the pair above: a dropped key here
    # round-trips the param back to the default trailing-length shape,
    # silently changing the C prototype on the next apply.
    if len(p) > 12 and p[12]:
        # gh-1097: a list stays a list. `str()` here would have persisted
        # `"['ny', 'nx']"` and read back as a one-element name.
        rec["derived"] = (
            list(p[12]) if isinstance(p[12], (list, tuple)) else p[12]
        )
    if len(p) > 13 and p[13]:
        rec["c_type"] = p[13]
    if len(p) > 14 and p[14]:
        rec["example_value"] = p[14]
    if len(p) > 16 and p[16]:
        rec["str_hint"] = p[16]
    # gh-2004: not truth-tested, so a `rank = 0` the author wrote
    # round-trips to the load that refuses it rather than vanishing on the
    # way.
    if len(p) > 17 and p[17] not in (None, ""):
        rec["rank"] = p[17]
    if len(p) > 18 and p[18] not in (None, ""):
        rec["elements_per_sample"] = p[18]
    return rec


def init_post_parse(cfg: dict, component: str) -> str:
    """Return the inline C snippet injected after PyArg_ParseTupleAndKeywords.

    Used to express dynamic defaults (e.g. ``noise_hi`` defaults to
    ``ref_len - 1`` when the caller omits it).  Empty string when absent.
    """
    return cfg.get(component, {}).get("init_post_parse", "")


def methods(cfg: dict, component: str) -> list[dict]:
    """Return declared extra methods for component (empty list if none)."""
    return list(cfg.get(component, {}).get("methods", []))


# gh-595: method shapes for which `return_type` is not a Python-bound scalar,
# so an unregistered spelling is legitimate rather than a typo.
#
# - result_fields: names the user's record struct (`peaks_result_t`), used as
#   the `<struct> *result` buffer element or, with `single`, returned by value.
# - codec: a codec-pack method has no C core at all — `_method.run` treats its
#   arg_type/return_type as inert placeholders (gh-554).
# - manual_stub: the C binding is hand-written and jm declares nothing for it
#   (gh-428).
# - varargs: jm writes a sacred *args/**kwargs binding whose signature the
#   manifest's return_type does not describe.
_RETURN_TYPE_EXEMPT_KEYS = ("result_fields", "codec", "manual_stub", "varargs")


def _return_type_error(
    entry: dict,
    what: str,
    exempt_keys: tuple,
    elements: "frozenset[str]" = frozenset(),
) -> str:
    """Validate one function/method entry's ``return_type``; "" when fine.

    Parameters
    ----------
    entry : dict
        A ``[[...functions]]`` or ``[[...methods]]`` table.
    what : str
        Human-readable location, e.g. ``"module 'ber' function
        'ber_lock_symbol'"``, used to open the message.
    exempt_keys : tuple of str
        Keys whose presence legitimises an unregistered ``return_type``.

    Returns
    -------
    str
        A multi-line error message, or ``""`` if the entry is valid.
    """
    rt = entry.get("return_type", "")
    # An absent return_type takes the generator default, which is registered.
    if not rt or any(entry.get(k) for k in exempt_keys):
        return ""
    if _T.is_supported_return_type(rt, allow_array=True):
        return ""
    # gh-1411: a name the component DECLARES is a legal type here. The CLI
    # front-end learned this in gh-1405 and this gate did not, so `jm method`
    # wrote a record reference that `jm apply` then refused -- on the very
    # manifest it had just written.
    if _element_base(rt) in elements:
        return ""
    help_text = _T.unsupported_return_type_help(rt)
    indented = "\n".join(f"  {line}" for line in help_text.splitlines())
    return f"{what}: unknown return_type '{rt}'.\n{indented}"


def _result_field_errors(entry: dict, what: str, face: str = "") -> list[str]:
    """Validate one entry's ``result_fields`` types (gh-598).

    Simpler than the ``return_type`` rule: a result field is always a scalar
    the binding has to convert into a Python object, so there is no shape that
    legitimises an unregistered type the way ``result_fields`` / ``out_type`` /
    ``codec`` do for a return type. Arrays are not a record field either.

    This is the backstop, not the primary fix — ``record_tuple_build`` now
    converts through ``_CTYPE_META``, so a registered type is *correct* rather
    than merely accepted. What remains is turning a genuine typo into a clear
    manifest error instead of a ``KeyError`` traceback from the renderer.

    Parameters
    ----------
    entry : dict
        A function/method table that may carry ``result_fields``.
    what : str
        Human-readable location, used to open each message.
    face : str, optional
        ``"method"`` or ``"function"``, for the hint an array type gets
        (:func:`_types.result_field_array_hint`).

    Returns
    -------
    list of str
        One message per offending field, in declaration order.
    """
    errors: list[str] = []
    for f in entry.get("result_fields", []) or []:
        ftype = f.get("type", "")
        if ftype in _T.SUPPORTED_TYPES:
            continue
        help_text = _T.unsupported_return_type_help(ftype, allow_void=False)
        hint = _T.result_field_array_hint(ftype, face)
        if hint:
            help_text = f"{hint}\n{help_text}"
        indented = "\n".join(f"  {line}" for line in help_text.splitlines())
        errors.append(
            f"{what}: result field {f.get('name', '?')!r} has unknown "
            f"type '{ftype}'.\n{indented}"
        )
    return errors


#: Keys whose presence means the ``type`` beside them is NOT jm's to resolve.
#:
#: ``header`` / ``capsule`` name a foreign C type the project owns (gh-432,
#: gh-790) — jm emits the spelling verbatim and never looks it up. ``enum``
#: means the declared type is the storage type behind a choice table, which
#: the enum machinery supplies. A table carrying any of these is skipped
#: rather than rejected: a false rejection of a legitimate declaration is a
#: worse failure than the traceback this check exists to replace.
_FOREIGN_TYPE_KEYS = ("header", "capsule", "enum")


def _element_base(spec: str) -> str:
    """*spec* with every trailing ``[]`` removed (gh-1411).

    The manifest gate asks whether a declared ELEMENT name explains a type,
    and a reference spells it either bare (``"iq16_t"``) or as an array
    (``"iq16_t[]"``). Purely syntactic, like `_T.array_elem_ctype`, but kept
    here because this module must not care whether the base is registered --
    that is exactly the question the caller is about to answer differently.

    Examples
    --------
    >>> _element_base("iq16_t[]"), _element_base("iq16_t")
    ('iq16_t', 'iq16_t')
    >>> _element_base("float _Complex[][]")
    'float _Complex'
    """
    while spec.endswith("[]"):
        spec = spec[:-2]
    return spec


def _usable_ctype(ctype: str) -> bool:
    """True when jm can resolve *ctype* through ``_CTYPE_META``.

    ``is_array_param_type`` is purely syntactic -- it asks only whether the
    spelling ends in ``[]`` -- so it says yes to ``unsigned[]`` as readily as
    to ``float[]``. Every caller here wants the stronger question, because
    what the renderer indexes is the ELEMENT type, and that is where the
    ``KeyError`` comes from.

    Examples
    --------
    >>> _usable_ctype("float"), _usable_ctype("float[]")
    (True, True)
    >>> _usable_ctype("float[64]"), _usable_ctype("float _Complex[][]")
    (True, True)
    >>> _usable_ctype("unsigned"), _usable_ctype("unsigned[]")
    (False, False)
    >>> _usable_ctype("path"), _usable_ctype("bytes")
    (True, True)
    """
    if _T.is_array_param_type(ctype):
        return _T.array_elem_ctype(ctype) in _T.SUPPORTED_TYPES
    return _T.is_valid_type(ctype) or ctype in _T.PSEUDO_TYPES


def _string_enum_spec_errors(cfg: dict) -> list[str]:
    """Every unreadable ``string_enum:`` type in the manifest (gh-2744).

    The class, not the instance: the flag refuses its own spelling, but a
    hand-edited TOML row reaches the same reader. A ``string_enum:`` spec can
    sit in any table with a ``type`` key -- an init param, a state field, a
    result field -- so every such value is asked
    :func:`_types.string_enum_spec_error`, whatever table holds it. Method and
    function ``params`` are skipped: :func:`_param_type_errors` already
    refuses every ``string_enum:`` spelling there (gh-2737), and a second
    message for the same row would only repeat it.

    Each message is opened by the row's dotted path from the manifest root.

    Examples
    --------
    >>> errs = _string_enum_spec_errors({"k": {"init_params": [
    ...     {"name": "kind", "type": "string_enum:lo,hi=lo"}]}})
    >>> errs[0].startswith("k.init_params[0]: string_enum choices")
    True
    >>> _string_enum_spec_errors({"k": {"methods": [
    ...     {"name": "run", "params": [{"name": "m",
    ...      "type": "string_enum:lo,hi=lo"}]}]}})
    []
    """
    errors: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            spec = node.get("type")
            if isinstance(spec, str) and _T.is_string_enum_type(spec):
                err = _T.string_enum_spec_error(spec)
                if err:
                    errors.append(f"{path}: {err}")
            for key, value in node.items():
                if key != "params":
                    walk(value, f"{path}.{key}" if path else key)
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{path}[{i}]")

    walk(cfg, "")
    return errors


def _param_type_errors(entry: dict, what: str) -> list[str]:
    """Validate one table's ``params`` types; [] when they are all usable.

    The sibling of :func:`_result_field_errors`, for the tables it never
    reached. That function's docstring gives the reason both exist -- "turning
    a genuine typo into a clear manifest error instead of a ``KeyError``
    traceback from the renderer" -- and gh-1037 is that same traceback from a
    table gh-598 did not cover.

    Accepts everything the ``jm method`` / ``jm function`` front-ends accept:
    a registered scalar or an array (``float[]``); an enum is ``type = "int"``
    plus an ``enum`` key. The init_param's enum spellings (``enum:kind``,
    ``string_enum:a,b``) are refused, naming the row that works (gh-2737).
    Any other type carrying :data:`_FOREIGN_TYPE_KEYS` is skipped.

    Parameters
    ----------
    entry : dict
        A table that may carry a ``params`` list.
    what : str
        Human-readable location, used to open each message.

    Returns
    -------
    list of str
        One message per offending param, in declaration order.

    Examples
    --------
    >>> _param_type_errors({"params": [{"name": "k", "type": "unsigned"}]},
    ...                    "'v' method 'run'")[0].splitlines()[0]
    "'v' method 'run': param 'k' has unknown type 'unsigned'."
    >>> _param_type_errors({"params": [{"name": "x", "type": "float[]"}]}, "w")
    []
    >>> _param_type_errors(
    ...     {"params": [{"name": "h", "type": "dp_plan_t *",
    ...                  "header": "dp/plan.h"}]}, "w")
    []
    >>> _param_type_errors(
    ...     {"params": [{"name": "m", "type": "string_enum:a,b"}]},
    ...     "w")[0].startswith("w: param 'm': `type = ")
    True
    >>> _param_type_errors({"params": [{"name": "k", "type": "wat_t"}],
    ...                     PARAMS_SPELLED_KEY: "extra_args"},
    ...                    "'v' method 'run'")[0].splitlines()[0]
    "'v' method 'run': extra_arg 'k' has unknown type 'wat_t'."
    """
    errors: list[str] = []
    # gh-1977: an `extra_args` row is named as the author spelled it; `load`
    # read it as `params` and left the spelling on the row (gh-2208).
    noun = (
        "extra_arg"
        if entry.get(PARAMS_SPELLED_KEY) == PARAMS_SYNONYM
        else "param"
    )
    for pm in entry.get("params", []) or []:
        # gh-2737: the init_param's enum spellings, which
        # `_declared_type_error` accepts for the init_param's sake. Beside
        # an `enum` key too: `type` is still the C type the prototype
        # declares, and `string_enum:a,b mode` is not one.
        spelled = _T.param_enum_spelling_error(
            str(pm.get("name", "?")), str(pm.get("type", ""))
        )
        if spelled:
            errors.append(f"{what}: {spelled}")
            continue
        err = _declared_type_error(
            pm, f"{what}: {noun} {pm.get('name', '?')!r}"
        )
        # gh-1908, gh-2132: a type `_declared_type_error` accepts may still
        # not be a bindable ARRAY -- `float[][]` binds flat, and `bool[]`
        # has no numpy dtype. The predicate `--param` asks on the command
        # line, asked of the row's type so the two paths cannot disagree.
        if not err and _foreign_free(pm):
            why = _T.array_type_error(str(pm.get("type", "")))
            if why:
                err = f"{what}: {noun} {pm.get('name', '?')!r}: {why}"
        # gh-2945: after the type, so `default = "[]"` is never advised on
        # an array that has no binding with any default.
        err = err or _param_default_error(
            pm, f"{what}: {noun} {pm.get('name', '?')!r}"
        )
        if err:
            errors.append(err)
    return errors


def _param_default_error(entry: dict, what: str) -> str:
    r"""Refuse a param ``default`` the binding has no way to honour (gh-2657).

    An array param takes only ``default = "[]"``: omitted, or passed as
    ``None``, it reaches the C call as ``NULL`` with length ``0`` -- the
    contract an init-param's has had since gh-611. Any other value
    (``"[1, 2]"``, ``"NULL"``) names an array jm would have to build, and
    rendering it as ``[]`` would silently disagree with the manifest.

    A ``path`` or ``bytes`` param takes none: the stub and docstring have no
    Python spelling for one, and before this the renderer raised a bare
    ``KeyError`` naming only the type.

    Examples
    --------
    >>> _param_default_error(
    ...     {"name": "xs", "type": "float[]", "default": "[]"}, "w")
    ''
    >>> _param_default_error(
    ...     {"name": "xs", "type": "float[]", "default": "[1]"}, "w"
    ... ).splitlines()[0]
    'w declares default = \'[1]\'; an array param takes only default = "[]".'
    >>> _param_default_error(
    ...     {"name": "p", "type": "path", "default": "NULL"}, "w"
    ... ).splitlines()[0]
    "w is a 'path' param and cannot declare a default."
    >>> _param_default_error(
    ...     {"name": "k", "type": "uint8_t", "default": "300"}, "w"
    ... ).split(" [")[0]
    'w: default `300` is out of range for `uint8_t`'
    """
    dflt = str(entry.get("default") or "").strip()
    ctype = str(entry.get("type", ""))
    if not dflt or any(entry.get(k) for k in _FOREIGN_TYPE_KEYS):
        return ""
    if ctype.endswith("[]") and dflt != "[]":
        return (
            f"{what} declares default = {dflt!r}; an array param takes only"
            ' default = "[]".\n'
            "  Omitted or passed as None, it then reaches the C call as NULL"
            " with length 0."
        )
    if ctype in _T.PSEUDO_TYPES:
        return (
            f"{what} is a {ctype!r} param and cannot declare a default.\n"
            "  Drop `default`, so the caller always passes one."
        )
    # gh-2137: the literal check `--param` asks on the command line, here
    # at load, so a manifest's refusal names the param too.
    why = _T.literal_default_error(ctype, dflt)
    return f"{what}: {why}" if why else ""


def _foreign_free(entry: dict) -> bool:
    """True when *entry*'s ``type`` is jm's own spelling to judge.

    A row carrying any of :data:`_FOREIGN_TYPE_KEYS` names a type jm does
    not register (a capsule's pointer, a foreign header's struct), so no
    predicate of jm's type tables applies to it.

    >>> _foreign_free({"type": "float[]"})
    True
    >>> _foreign_free({"type": "dp_t *", "capsule": "dp.t"})
    False
    """
    return not any(entry.get(k) for k in _FOREIGN_TYPE_KEYS)


def _kind_array_type_errors(cfg: dict) -> "list[str]":
    """Every array a kind module declares that has no binding (gh-2132).

    The kind modules' rows that take an ARRAY are few -- every other row
    crosses as one C scalar and `_capsule.scalar_meta` refuses an array
    there (gh-2009), a composer's tables carry none. Those that do:

    - a handle method's ``args`` rows and its ``returns``;
    - a capsule method's ``arg_type`` (asked by the method check, which a
      capsule's ``methods`` already pass through) and ``return_type``.

    Each is asked :func:`_types.array_type_error`, the predicate ``jm
    method`` asks, so a ``bool[]`` or a ``float[][]`` is refused at load
    -- for ``apply``, ``status`` and every other reader -- rather than by
    the renderer's lookup, and a ``[][]`` is named as 2-D.

    Examples
    --------
    >>> cfg = {"module": {"h": {"kind": "handle", "methods": [
    ...     {"name": "op", "fn": "f", "returns": "bool[]",
    ...      "args": [{"name": "x", "type": "float[][]"}]}]}}}
    >>> [e.split(":")[0] for e in _kind_array_type_errors(cfg)]
    ["handle module 'h' method 'op' args row 'x'", "handle module 'h' method 'op' returns"]
    """
    errors: list[str] = []

    def ask(where: str, spec: object) -> None:
        why = _T.array_type_error(str(spec or ""))
        if why:
            errors.append(f"{where}: {why}")

    for mod in modules(cfg):
        kind = module_kind(cfg, mod)
        if kind == "handle":
            for m in handle_methods(cfg, mod):
                where = f"handle module {mod!r} method {m.get('name')!r}"
                for a in m.get("args") or []:
                    if _foreign_free(a):
                        ask(
                            f"{where} args row {a.get('name')!r}",
                            a.get("type"),
                        )
                ask(f"{where} returns", m.get("returns"))
        elif kind == "capsule":
            for m in module_methods(cfg, mod):
                where = f"capsule module {mod!r} method {m.get('name')!r}"
                ask(f"{where} return_type", m.get("return_type"))
    return errors


def _unread_default_errors(cfg: dict) -> "list[str]":
    """Every ``default`` on an array that no face would read (gh-2945).

    An object's, view's, method's and module function's array honour
    ``default = "[]"`` (:func:`_param_default_error` for the last two). These
    rows accepted the key and dropped it -- the argument stayed required, or
    a docstring named a default the binding never applied:

    * a handle method's array ``args`` row;
    * a composer source or segment ``bytes`` / ``complex`` field;
    * an ``optional`` (dispatch) array, omittable by that key alone;
    * an ``[[<component>.array_args]]`` row, always required;
    * a ``path`` / ``bytes`` init-param, always required.

    Examples
    --------
    >>> cfg = {"a": {"init_params": [
    ...     {"name": "x", "type": "float[]", "optional": True,
    ...      "create_fn": "f", "default": "[]"}]}}
    >>> _unread_default_errors(cfg)[0].split(":")[0]
    "'a' init_param 'x'"
    """
    errors: list[str] = []

    def refuse(where: str, row: dict, why: str) -> None:
        if str(row.get("default", "")).strip():
            errors.append(
                f"{where}: `default = {row['default']!r}` is read by"
                f" nothing here, since {why}. Drop `default`."
            )

    for comp in components(cfg):
        tables = [(f"{comp!r}", cfg.get(comp, {}))]
        tables += [
            (f"{comp!r} view {v.get('class_name', '?')!r}", v)
            for v in views(cfg, comp)
        ]
        for owner, table in tables:
            for ip in table.get("init_params", []) or []:
                where = f"{owner} init_param {ip.get('name', '?')!r}"
                if _truthy(ip.get("optional")):
                    refuse(
                        where,
                        ip,
                        "an `optional` array is already omittable: omitted,"
                        " the default constructor is called without it",
                    )
                elif ip.get("type") in _T.PSEUDO_TYPES:
                    refuse(
                        where,
                        ip,
                        f"a {ip['type']!r} param is always passed by the"
                        " caller",
                    )
        for row in cfg.get(comp, {}).get("array_args", []) or []:
            refuse(
                f"{comp!r} array_arg {row.get('name', '?')!r}",
                row,
                "an array_args row is always passed by the caller (an"
                " init_params row can be omitted)",
            )
    for mod in modules(cfg):
        kind = module_kind(cfg, mod)
        if kind == "handle":
            for m in handle_methods(cfg, mod):
                for a in m.get("args") or []:
                    if str(a.get("type", "")).endswith("[]"):
                        refuse(
                            f"handle module {mod!r} method"
                            f" {m.get('name')!r} args row {a.get('name')!r}",
                            a,
                            "a handle method's array is always passed by"
                            " the caller",
                        )
        elif kind == "composer":
            table = cfg.get("module", {}).get(mod, {})
            for part in ("source", "segment"):
                for f in (table.get(part) or {}).get("fields") or []:
                    if _truthy(f.get("bytes")) or _truthy(f.get("complex")):
                        refuse(
                            f"composer module {mod!r} {part} field"
                            f" {f.get('name')!r}",
                            f,
                            "a bytes or complex field starts empty",
                        )
    return errors


def _init_param_array_error(entry: dict, what: str) -> str:
    """Why an init-param's array type has no binding, or ``""`` (gh-2132).

    The constructor's half of :func:`_types.array_type_error`: its ``T[][]``
    is legal (two extents), its element still needs a numpy dtype. The
    predicate ``--init-param`` asks on the command line.

    >>> _init_param_array_error({"name": "h", "type": "bool[]"}, "x")[:20]
    "x: 'bool[]' has no n"
    >>> _init_param_array_error({"name": "h", "type": "float[][]"}, "x")
    ''
    """
    if not _foreign_free(entry) or entry.get("role"):
        return ""
    why = _T.array_type_error(str(entry.get("type", "")), allow_2d=True)
    return f"{what}: {why}" if why else ""


def _declared_type_error(entry: dict, what: str) -> str:
    """Validate one ``type``-bearing table; "" when it is usable.

    Shared by params and init-params so the two cannot drift into accepting
    different spellings of the same declaration -- they are the same question
    asked at two sites, and jm resolves both through ``_CTYPE_META``.

    Parameters
    ----------
    entry : dict
        A table carrying a ``type`` key.
    what : str
        Human-readable location, already naming the entry, used to open the
        message.

    Returns
    -------
    str
        The message, or ``""`` when the type is usable.

    Examples
    --------
    >>> _declared_type_error({"type": "size_t"}, "x")
    ''
    >>> _declared_type_error({"type": "enum:kind"}, "x")
    ''
    >>> _declared_type_error({"type": "nope"}, "x").splitlines()[0]
    "x has unknown type 'nope'."
    """
    if not _foreign_free(entry):
        return ""
    # A codec param's shape comes from its `role` and the `[codec.X]` table,
    # not from a `type` beside it -- `{"name": "value", "role": "variant"}`
    # declares no type, and an absent key is not a wrong one.
    if entry.get("role") or "type" not in entry:
        return ""
    ctype = entry.get("type", "")
    if (
        _usable_ctype(ctype)
        or _T.is_enum_ref(ctype)
        or _T.is_string_enum_type(ctype)
    ):
        return ""
    help_text = _T.unsupported_return_type_help(ctype, allow_void=False)
    indented = "\n".join(f"  {line}" for line in help_text.splitlines())
    return f"{what} has unknown type '{ctype}'.\n{indented}"


def _arg_type_error(
    entry: dict,
    what: str,
    elements: "frozenset[str]" = frozenset(),
    recs: "list[dict] | None" = None,
) -> str:
    """Validate one method's ``arg_type``; "" when it is usable.

    ``void`` is the no-input spelling and always valid. The shapes that make
    a return type inert make an ``arg_type`` inert too: a ``varargs`` or
    ``manual_stub`` method has a hand-written binding, and a ``codec`` method
    takes its input from the codec table.

    Examples
    --------
    >>> _arg_type_error({"arg_type": "void"}, "x")
    ''
    >>> _arg_type_error({"arg_type": "nope", "varargs": True}, "x")
    ''
    >>> _arg_type_error({"arg_type": "nope"}, "x").splitlines()[0]
    "x has unknown arg_type 'nope'."
    """
    if any(is_set(entry, k) for k in ("varargs", "manual_stub", "codec")):
        return ""
    ctype = entry.get("arg_type", "void")
    # gh-2132: a declared SCALAR element is an alias for its type, and the
    # binding indexes the type: `s[]` over `type = "bool"` crashed the render
    # where `bool[]` is refused. Resolved first, as `--arg-type` does.
    from . import _record

    named = ctype
    ctype = _record.resolve_element(str(ctype), recs)
    if ctype != named:
        what = f"{what} (record {_element_base(named)!r})"
    if ctype == "void" or _usable_ctype(ctype):
        # gh-1908, gh-2132: the array half of `--arg-type`'s own check.
        why = _T.array_type_error(str(ctype), elements)
        return f"{what}: arg_type {why}" if why else ""
    # gh-1411: as _return_type_error above -- `arg_type = "iq16_t[]"` is how
    # rows of a declared struct cross in, and this gate refused every one.
    if _element_base(ctype) in elements:
        return ""
    help_text = _T.unsupported_return_type_help(ctype, allow_void=True)
    indented = "\n".join(f"  {line}" for line in help_text.splitlines())
    return f"{what} has unknown arg_type '{ctype}'.\n{indented}"


def _out_type_error(entry: dict, what: str, *, function: bool = False) -> str:
    """Validate one entry's ``out_type``; "" when the binding can use it.

    gh-1977. ``out_type`` names the element of an ndarray the binding
    allocates, so it is asked :func:`_types.is_out_type` -- the predicate
    ``--out-type`` asks on the command line. Left unchecked, a row the CLI
    refuses reached ``_CTYPE_TO_NPY[out_type]`` in the render, and ``status``
    and ``apply`` died with a bare ``KeyError``.

    A method's ``out_type`` is that element and nothing else. When the
    method is an array result whose element is ``void``,
    :func:`_outbuf.element_why_not` refuses the row at the render, in words
    about the element; this leaves the row to it, so one row gets one
    refusal. A module function's grammar is wider (gh-128, gh-1180): a
    ``[param]`` suffix names the length argument, and ``"str"`` is a
    variable-output function's text result. Its element is what
    :func:`_types.parse_out_type` resolves.

    Parameters
    ----------
    entry : dict
        A ``[[<obj>.methods]]`` or ``[[module.<m>.functions]]`` table.
    what : str
        Human-readable location, used to open the message.
    function : bool, optional
        *entry* is a module function, read with the function grammar.

    Returns
    -------
    str
        The message, or ``""`` when ``out_type`` is absent or usable.

    Examples
    --------
    >>> _out_type_error({"out_type": "float"}, "x")
    ''
    >>> _out_type_error({"out_type": "void"}, "x").splitlines()[0]
    "x: out_type 'void' has no numpy equivalent."
    >>> _out_type_error({"out_type": "float64[M]"}, "x", function=True)
    ''
    >>> _out_type_error({"out_type": "str", "variable_output": True}, "x",
    ...                 function=True)
    ''
    """
    out_type = entry.get("out_type")
    if not out_type:
        return ""
    elem = str(out_type)
    hint = ""
    if function:
        if elem == "str":
            if _truthy(entry.get("variable_output")):
                return ""
            hint = (
                "\n  'str' is a variable-output function's text result; it"
                " needs variable_output = true."
            )
        elem = _T.parse_out_type(elem)[0]
    else:
        from . import _outbuf

        # The same coercions `_apply._replay_method` applies, so this asks
        # about the row the render will see.
        if _outbuf.element_why_not(
            what,
            variable_output=_truthy(entry.get("variable_output")),
            batch=_truthy(entry.get("batch")),
            record_dtype=entry.get("record_dtype", ""),
            borrow=_truthy(entry.get("borrow")),
            out_type=elem,
            return_type=entry.get("return_type", "float _Complex"),
        ):
            return ""
    if _T.is_out_type(elem):
        return ""
    supported = ", ".join(sorted(_T.SUPPORTED_ARRAY_CTYPES))
    return (
        f"{what}: out_type {out_type!r} has no numpy equivalent.\n"
        f"  Supported: {supported}{hint}"
    )


def _multi_output_errors(entry: dict, what: str) -> list[str]:
    """Validate one method's ``multi_output`` types; [] when all are usable.

    gh-1977. Each entry is an extra ``<T> *outN`` the kernel fills, asked
    :func:`_types.is_multi_output_type` -- the predicate ``--multi-output``
    asks on the command line. Left unchecked, an entry the CLI refuses
    reached ``_CTYPE_META[rt]["zero"]`` in the render as a bare
    ``KeyError``. A bare string is refused as one message rather than read
    character by character, which is what iterating it would do.

    Parameters
    ----------
    entry : dict
        A ``[[<obj>.methods]]`` table.
    what : str
        Human-readable location, used to open each message.

    Returns
    -------
    list of str
        One message per offending entry, in declaration order.

    Examples
    --------
    >>> _multi_output_errors({"multi_output": ["uint8_t", "bool"]}, "x")
    []
    >>> _multi_output_errors({"multi_output": ["void"]}, "x")[0].splitlines()[0]
    "x: multi_output type 'void' is not supported."
    >>> print(_multi_output_errors({"multi_output": "int"}, "x")[0])
    x: multi_output must be a list of types, e.g. multi_output = ["int"].
    """
    outs = entry.get("multi_output")
    if not outs:
        return []
    if not isinstance(outs, list):
        return [
            f"{what}: multi_output must be a list of types, e.g. "
            f'multi_output = ["{outs}"].'
        ]
    errors: list[str] = []
    for rt in outs:
        if _T.is_multi_output_type(str(rt)):
            continue
        help_text = _T.unsupported_return_type_help(str(rt), allow_void=False)
        indented = "\n".join(f"  {line}" for line in help_text.splitlines())
        errors.append(
            f"{what}: multi_output type {rt!r} is not supported.\n{indented}"
        )
    return errors


#: The method shapes whose CPython function jm does not write, so no ``nogil``
#: can reach a generated kernel call (gh-2259): ``varargs`` registers a
#: function the author writes; ``manual_stub`` leaves the binding whole.
NOGIL_UNWRITTEN_SHAPES = ("varargs", "manual_stub")


def _nogil_errors(entry: dict, what: str) -> list[str]:
    """Refuse ``nogil`` on a method whose binding jm does not write.

    gh-2259. ``nogil`` releases the GIL around the kernel call jm
    generates, and every shape jm writes now honours it -- the emitter is
    `_context._methods._nogil_call`. A :data:`NOGIL_UNWRITTEN_SHAPES`
    method has no generated call: the key was accepted and ignored, so the
    author believed the GIL released around a kernel that ran holding it.
    The release belongs in the binding the author writes.

    The ONE answer, asked by ``jm method --nogil`` before it writes and by
    :func:`manifest_type_errors` before ``apply`` does.

    Examples
    --------
    >>> _nogil_errors({"nogil": True, "variable_output": True}, "m")
    []
    >>> print(_nogil_errors({"nogil": True, "varargs": True}, "m")[0])
    m: nogil releases the GIL around a kernel call jm writes, and a varargs
      method's CPython function is yours. Release it there
      (Py_BEGIN_ALLOW_THREADS ... Py_END_ALLOW_THREADS) and drop nogil.
    """
    if not _truthy(entry.get("nogil")):
        return []
    return [
        f"{what}: nogil releases the GIL around a kernel call jm writes, "
        f"and a {shape}\n  method's CPython function is yours. Release it "
        "there\n  (Py_BEGIN_ALLOW_THREADS ... Py_END_ALLOW_THREADS) and drop "
        "nogil."
        for shape in NOGIL_UNWRITTEN_SHAPES
        if is_set(entry, shape)
    ][:1]


def _out_cols_errors(entry: dict, what: str) -> list[str]:
    """Validate one method's ``out_cols``; [] when absent or usable.

    gh-2115. ``out_cols`` makes a ``variable_output`` result a matrix: the
    kernel still fills a flat buffer and returns an element count, and the
    binding hands back ``(count / out_cols, out_cols)``. That only means
    something for exactly one flat output array, so the shapes that have no
    such array are refused here, at load, rather than rendered into a binding
    that quietly ignores the key.

    Parameters
    ----------
    entry : dict
        One ``[[<component>.methods]]`` entry.
    what : str
        How the caller names the entry in a message.

    Returns
    -------
    list of str
        One message per problem.

    Examples
    --------
    >>> _out_cols_errors({"name": "push"}, "x")
    []
    >>> _out_cols_errors({"out_cols": "state->n", "variable_output": True}, "x")
    []
    >>> _out_cols_errors({"out_cols": 8}, "x")[0]
    'x: out_cols needs variable_output = true: a fixed-size result has no row count to derive from the kernel.'
    >>> _out_cols_errors({"out_cols": 0, "variable_output": True}, "x")[0]
    'x: out_cols must be a positive integer or a non-empty C expression, got 0.'
    >>> _out_cols_errors(
    ...     {"out_cols": 4, "variable_output": True, "multi_output": ["int"]},
    ...     "x",
    ... )[0]
    'x: out_cols reshapes ONE output array; this method also declares multi_output.'
    """
    if "out_cols" not in entry:
        return []
    cols = entry["out_cols"]
    if isinstance(cols, bool) or not (
        (isinstance(cols, int) and cols >= 1)
        or (isinstance(cols, str) and cols.strip())
    ):
        return [
            f"{what}: out_cols must be a positive integer or a non-empty "
            f"C expression, got {cols!r}."
        ]
    errors: list[str] = []
    if not _truthy(entry.get("variable_output")):
        errors.append(
            f"{what}: out_cols needs variable_output = true: a fixed-size "
            f"result has no row count to derive from the kernel."
        )
    if entry.get("multi_output"):
        errors.append(
            f"{what}: out_cols reshapes ONE output array; this method also "
            f"declares multi_output."
        )
    if entry.get("record_dtype"):
        errors.append(
            f"{what}: out_cols reshapes a flat array of scalars; "
            f"record_dtype already gives every row its own columns."
        )
    return errors


def _short_out_errors(entry: dict, what: str) -> list[str]:
    """Validate one method's ``short_out``; [] when absent or usable.

    gh-2230. ``short_out = true`` lifts the minimum an ``out=`` buffer must
    hold: without it a caller's buffer must be at least what the binding
    would have allocated itself (``_context._methods._capacity_exprs``),
    which is what makes a short one an error. A backpressure kernel's
    contract is the opposite -- a short buffer is how the caller asks for
    less, the kernel writes what fits and the object reports how much input
    it took -- and that contract needs two things the key cannot supply:

    * ``pass_capacity``, because only a kernel TOLD the buffer's real size
      can stop at it. Without it the kernel writes blind, and the minimum is
      the only thing between a short buffer and an overrun;
    * an ``out=`` buffer to relax, which is :func:`_outbuf.why_not`'s
      answer. (A ``batch`` method refuses it with every other key its 1:1
      binding does not read: ``_method.batch_why_not``, gh-2261.)

    Each is refused here, at load, rather than rendered into a binding that
    ignores the key -- or, without ``pass_capacity``, one that overruns.

    Parameters
    ----------
    entry : dict
        One ``[[<component>.methods]]`` entry.
    what : str
        How the caller names the entry in a message.

    Returns
    -------
    list of str
        One message per problem.

    Examples
    --------
    >>> _short_out_errors({"name": "push"}, "x")
    []
    >>> _short_out_errors({"short_out": True, "variable_output": True,
    ...                    "pass_capacity": True}, "x")
    []
    >>> errs = _short_out_errors(
    ...     {"short_out": True, "variable_output": True}, "x")
    >>> errs[0].startswith("x: short_out needs pass_capacity = true")
    True
    >>> errs = _short_out_errors(
    ...     {"short_out": True, "pass_capacity": True}, "x")
    >>> errs[0].startswith("x: short_out needs variable_output = true")
    True
    >>> _short_out_errors({"short_out": "yes"}, "x")
    ["x: short_out must be true or false, got 'yes'."]
    """
    if "short_out" not in entry:
        return []
    flag = entry["short_out"]
    if not isinstance(flag, bool):
        return [f"{what}: short_out must be true or false, got {flag!r}."]
    if not flag:
        return []
    from . import _outbuf

    errors: list[str] = []
    why = _outbuf.why_not(
        variable_output=_truthy(entry.get("variable_output")),
        multi_output=bool(entry.get("multi_output")),
        has_arg=str(entry.get("arg_type") or "void") != "void",
        params=list(entry.get("params") or []),
    )
    if not _truthy(entry.get("variable_output")):
        errors.append(
            f"{what}: short_out needs variable_output = true: only a "
            f"variable_output method takes an out= buffer to relax."
        )
    elif why:
        errors.append(
            f"{what}: short_out relaxes the out= buffer, and this method "
            f"has none ({why})."
        )
    if not _truthy(entry.get("pass_capacity")):
        errors.append(
            f"{what}: short_out needs pass_capacity = true: only a kernel "
            f"told its buffer's real size can stop at it, and without that "
            f"a buffer smaller than max_out() is an overrun."
        )
    return errors


def _no_count_errors(entry: dict, what: str) -> list[str]:
    """Validate one method's ``no_count``; [] when absent or usable.

    gh-2233. A ``variable_output`` method with a ``void`` input and no
    ``params`` is the generator shape: jm synthesizes a leading Python
    ``count`` for it and hands the kernel ``size_t n``. ``no_count = true``
    removes both, for a kernel whose result is sized by the object alone --
    the kernel is called ``fn(state, out[, max_out])`` and its
    ``<fn>_max_out(state)`` takes only the state. That only means something
    on the one shape that HAS a synthesized count, so every other shape is
    refused here, at load, rather than rendered into a binding that quietly
    ignores the key. (A header whose ``_max_out`` still takes a count is the
    render's refusal, because only the render reads the header.)

    Parameters
    ----------
    entry : dict
        One ``[[<component>.methods]]`` entry.
    what : str
        How the caller names the entry in a message.

    Returns
    -------
    list of str
        One message per problem.

    Examples
    --------
    >>> _no_count_errors({"name": "flush"}, "x")
    []
    >>> _no_count_errors(
    ...     {"no_count": True, "variable_output": True, "arg_type": "void"},
    ...     "x",
    ... )
    []
    >>> _no_count_errors({"no_count": "yes"}, "x")[0]
    "x: no_count must be true or false, got 'yes'."
    >>> print(_no_count_errors({"no_count": True}, "x")[0])
    x: no_count needs variable_output = true: a fixed-size result has no count to drop.
    >>> print(_no_count_errors(
    ...     {"no_count": True, "variable_output": True, "arg_type": "float"},
    ...     "x",
    ... )[0])
    x: no_count needs arg_type = "void": an input's length is the count, and the kernel is handed it.
    """
    if "no_count" not in entry:
        return []
    flag = entry["no_count"]
    if not isinstance(flag, bool):
        return [f"{what}: no_count must be true or false, got {flag!r}."]
    if not flag:
        return []
    errors: list[str] = []
    if not _truthy(entry.get("variable_output")):
        errors.append(
            f"{what}: no_count needs variable_output = true: a fixed-size "
            f"result has no count to drop."
        )
    if (entry.get("arg_type") or "void") != "void":
        errors.append(
            f'{what}: no_count needs arg_type = "void": an input\'s length '
            f"is the count, and the kernel is handed it."
        )
    if entry.get("params"):
        errors.append(
            f"{what}: no_count needs a method with no params: with params "
            f"jm synthesizes no count, so there is nothing to drop."
        )
    for key in ("count_default", "count_name"):
        if entry.get(key):
            errors.append(
                f"{what}: {key} describes the synthesized count, which "
                f"no_count removes; drop one of the two."
            )
    if entry.get("result_fields") and not entry.get("record_dtype"):
        errors.append(
            f"{what}: no_count needs a variable_output array result; a "
            f"record or list-of-records result takes no count."
        )
    return errors


def manifest_type_errors(cfg: dict) -> list[str]:
    """Every unusable type declared anywhere in the manifest.

    The manifest is the project's SSOT, but until gh-595 nothing checked the
    types it declared, and both tables that consumed them fell through
    silently rather than failing:

    - an unregistered ``return_type`` generated a binding that called the C
      function, discarded its result and returned ``None`` (gh-595);
    - an unmapped ``result_fields`` type reached ``Py_BuildValue`` under an
      ``int`` format with no cast, truncating wide values (gh-598).

    Both compiled cleanly. ``jm apply`` calls this and refuses to generate when
    it returns anything, which is the manifest-path counterpart of the check
    the ``jm function`` / ``jm method`` front-ends have always done.

    Covers module functions, component methods, view methods, capsule /
    composer module methods, and each component's own step() ``arg_type`` /
    ``return_type`` (gh-1884, asked :func:`_types.step_type_error`) — every
    table whose types reach a generated binding. gh-1977 added the
    output-side keys of the first three, which reached the render unchecked:
    ``out_type`` (methods and functions), ``multi_output`` and
    ``extra_args`` (methods). Each is asked the predicate its command-line
    flag asks, so a row ``jm method`` refuses is one ``apply`` refuses too.

    Parameters
    ----------
    cfg : dict
        Parsed ``just-makeit.toml`` (including any merged fragments).

    Returns
    -------
    list of str
        One message per offending declaration, in manifest order. Empty when
        the manifest is clean.

    Examples
    --------
    >>> cfg = {"module": {"ber": {"functions": [
    ...     {"name": "lock", "return_type": "long"}]}}}
    >>> print(manifest_type_errors(cfg)[0].splitlines()[0])
    module 'ber' function 'lock': unknown return_type 'long'.
    >>> cfg = {"det": {"methods": [{"name": "scan", "return_type": "hit_t",
    ...     "result_fields": [{"name": "idx", "type": "wat_t"}]}]}}
    >>> print(manifest_type_errors(cfg)[0].splitlines()[0])
    'det' method 'scan': result field 'idx' has unknown type 'wat_t'.
    """
    errors: list[str] = []
    # gh-2744: a hand-edited `string_enum:` spec reaches the same reader the
    # flag's spec does, so every table's spec is asked the same question.
    errors.extend(_string_enum_spec_errors(cfg))
    # gh-2132: the array-bearing rows of the handle and capsule kinds.
    errors.extend(_kind_array_type_errors(cfg))
    # gh-2945: a `default` on an array that no face reads.
    errors.extend(_unread_default_errors(cfg))

    # gh-1450: `enumerators` binds each choice to a C constant, so a list
    # that does not line up with `values` would bind choices to the wrong
    # constants -- a silent shift, the exact failure it exists to end.
    for e in cfg.get("enum", []):
        values, consts = e.get("values", []), e.get("enumerators")
        if not consts:
            continue
        where = f"[[enum]] '{e.get('name')}'"
        if len(consts) != len(values):
            errors.append(
                f"{where}: {len(consts)} enumerators for {len(values)}"
                " values -- one C constant per choice, in the same order."
            )
        bad = [c for c in consts if not _re.fullmatch(r"[A-Za-z_]\w*", str(c))]
        if bad:
            errors.append(
                f"{where}: enumerators must be C identifiers: {bad}."
            )
        eq = [v for v in values if "=" in str(v) or "," in str(v)]
        if eq:
            errors.append(
                f"{where}: a choice cannot contain '=' or ',': {eq}."
            )

    def _check(
        entry: dict,
        what: str,
        exempt: tuple,
        elements: "frozenset[str]" = frozenset(),
        outputs: str = "",
        recs: "list[dict] | None" = None,
    ) -> None:
        err = _return_type_error(entry, what, exempt, elements)
        if err:
            errors.append(err)
        errors.extend(_result_field_errors(entry, what, outputs))
        # gh-1037: the input side of the same declaration. Left unchecked
        # these reached `_CTYPE_META[...]` in the renderer and raised a bare
        # `KeyError: 'unsigned'` -- and under `apply`, whose replay runs
        # inside deferred-flush scopes, the traceback could be replaced
        # outright by a false error about an unrelated object.
        err = _arg_type_error(entry, what, elements, recs)
        if err:
            errors.append(err)
        errors.extend(_param_type_errors(entry, what))
        # gh-1977: the output-side keys, on the faces whose vocabulary has
        # them (`_keys.METHOD_KEYS`, `_keys.FUNCTION_KEYS`); a capsule or
        # composer method has neither key.
        if outputs:
            err = _out_type_error(entry, what, function=outputs == "function")
            if err:
                errors.append(err)
        if outputs == "method":
            errors.extend(_nogil_errors(entry, what))
            errors.extend(_multi_output_errors(entry, what))
            errors.extend(_out_cols_errors(entry, what))
            errors.extend(_short_out_errors(entry, what))
            errors.extend(_no_count_errors(entry, what))

    for mod in modules(cfg):
        # gh-2889: resolved, as a method's are below.
        for fn in resolved_functions(cfg, mod):
            # A function's out_type forces the C return to void and makes
            # return_type inert (see _render.fn_c_decl), so it exempts too.
            _check(
                fn,
                f"module {mod!r} function {fn.get('name', '?')!r}",
                _RETURN_TYPE_EXEMPT_KEYS + ("out_type",),
                outputs="function",
            )
        for m in module_methods(cfg, mod):
            _check(
                m,
                f"module {mod!r} method {m.get('name', '?')!r}",
                _RETURN_TYPE_EXEMPT_KEYS,
            )
    for comp in components(cfg):
        # gh-1884: the component's own step() input and output, asked what
        # `--arg-type` / `--return-type` ask on the command line. Unchecked
        # here, a string step type reached the render and `apply` wrote a
        # binding that fails its own tests or segfaults. An absent key is
        # the default, which is legal.
        for key in ("arg_type", "return_type"):
            declared = cfg.get(comp, {}).get(key)
            if declared is None:
                continue
            err = _T.step_type_error(f"{comp!r} {key}", str(declared))
            if err:
                first, *rest = err.splitlines()
                errors.append("\n".join([first] + [f"  {r}" for r in rest]))
        # gh-1037: the constructor's own inputs. This is the table the issue
        # was filed against -- an unknown init-param type crashed the render.
        for ip in cfg.get(comp, {}).get("init_params", []) or []:
            err = _declared_type_error(
                ip, f"{comp!r} init_param {ip.get('name', '?')!r}"
            ) or _init_param_array_error(
                ip, f"{comp!r} init_param {ip.get('name', '?')!r}"
            )
            if err:
                errors.append(err)
        # gh-2132: a view's own constructor inputs, asked what its
        # parent's are -- the same table shape, the same renderer.
        for v in views(cfg, comp):
            for ip in v.get("init_params", []) or []:
                what = (
                    f"{comp!r} view {v.get('class_name', '?')!r} init_param"
                    f" {ip.get('name', '?')!r}"
                )
                err = _declared_type_error(ip, what) or (
                    _init_param_array_error(ip, what)
                )
                if err:
                    errors.append(err)
        # gh-1411: read from the manifest rather than a second list, so the
        # gate cannot fall behind what the project declares -- the same rule
        # the CLI's own hatch follows (`_cli_method.py`).
        comp_records = records(cfg, comp)
        comp_elements = frozenset(record_names(cfg, comp))
        # gh-2889: resolved, so a `single` returning a declared struct --
        # this component's or another's -- carries its columns, and its
        # struct `return_type` is exempt as a restated one is.
        for m in resolved_methods(cfg, comp):
            _check(
                m,
                f"{comp!r} method {m.get('name', '?')!r}",
                _RETURN_TYPE_EXEMPT_KEYS,
                comp_elements,
                outputs="method",
                recs=comp_records,
            )
        for v in views(cfg, comp):
            vname = v.get("class_name", "?")
            for m in resolved_methods(cfg, comp, view_methods(v)):
                # A view is a second Python class over ONE C core, so it
                # speaks the elements its parent component declares.
                _check(
                    m,
                    f"{comp!r} view {vname!r} method {m.get('name', '?')!r}",
                    _RETURN_TYPE_EXEMPT_KEYS,
                    comp_elements,
                    outputs="method",
                    recs=comp_records,
                )
    return errors


def add_method(cfg: dict, component: str, method: dict) -> dict:
    """Append a method entry to the component's methods list."""
    cfg.setdefault(component, {}).setdefault("methods", []).append(method)
    return cfg


def param_headers(cfg: dict, component: str) -> list[str]:
    """Headers declared on method params (gh-432), deduped, declaration order.

    A capsule-typed param's foreign C type may live in a header outside the
    ``<dep>/<dep>_core.h`` convention (e.g. ``telemetry/telemetry.h``); the
    per-param ``header`` key names it and this collects every such header for
    the component so the include-injection paths can reach it.

    gh-790: init-params are collected too, and FIRST. A capsule-typed
    init-param puts the foreign type in the ``<comp>_create()`` prototype —
    which sits in the sacred ``_core.h`` — so without its header the header
    does not even parse. Method params put theirs in the method's prototype,
    in the same header; both are the same key and the same list.

    gh-3001: a view's params are in that list too, each in the header that
    declares the function naming its type. A view's OWN init-params are the
    prototype of its ``create_fn``, so they go where that is declared
    (:func:`view_create_core`): the parent, or the object ``create_core``
    names, of whatever module the view's class lives in. A view that
    inherits the parent's init-params adds nothing: the parent's header
    already includes theirs, and a ``create_core`` object includes the
    parent's header. A view's method params go to the parent, whose core
    holds every view method.

    >>> cfg = {"o": {"views": [{"class_name": "V", "create_fn": "o_v",
    ...     "init_params": [{"name": "t", "type": "t_t *", "header": "t.h"}],
    ...     "methods": [{"name": "m", "params": [
    ...         {"name": "u", "type": "u_t *", "header": "u.h"}]}]}]},
    ...     "app": {}}
    >>> param_headers(cfg, "o")
    ['t.h', 'u.h']
    >>> cfg["o"]["views"][0]["create_core"] = "app"
    >>> param_headers(cfg, "o"), param_headers(cfg, "app")
    (['u.h'], ['t.h'])
    """
    return list(param_header_types(cfg, component))


def param_header_types(cfg: dict, component: str) -> "dict[str, list[str]]":
    """:func:`param_headers`, each header with the C types the params that
    name it declare (gh-3001): what the include has to provide the core.

    >>> cfg = {"o": {"methods": [{"name": "m", "params": [
    ...     {"name": "t", "type": "t_t *", "header": "t.h"}]}]}}
    >>> param_header_types(cfg, "o")
    {'t.h': ['t_t *']}
    """
    out: "dict[str, list[str]]" = {}
    for _where, header, ctype in param_header_rows(cfg, component):
        types = out.setdefault(header, [])
        if ctype and ctype not in types:
            types.append(ctype)
    # gh-1310: a macro family's header is one more include the sacred header
    # cannot parse without -- its `DECLARE_...(...)` line invokes a macro
    # defined there. Same list, so every path that includes the headers above
    # (both renders and both `apply` injections) includes this one too.
    fam = core_family(cfg, component)
    if fam and fam.header:
        out.setdefault(fam.header, [])
    return out


def param_header_rows(
    cfg: dict, component: str
) -> "list[tuple[str, str, str]]":
    """``(param, header, C type)`` for each param that puts a foreign type in
    *component*'s ``_core.h`` (gh-3003): the one list of them, which
    :func:`param_header_types` groups by header. *param* is how a message
    names it. A param with no ``header`` is not one.

    >>> param_header_rows({"o": {"methods": [{"name": "m", "params": [
    ...     {"name": "u", "type": "u_t *", "header": "u.h"}]}]}}, "o")
    [('method `m` param `u`', 'u.h', 'u_t *')]
    """
    # An init-param is a TUPLE and a method param is a DICT, so the two are
    # gathered apart and then read one way each.
    ctor_rows = [("", ip) for ip in init_params(cfg, component)]
    method_rows = [("", m) for m in methods(cfg, component)]
    for owner in components(cfg):
        for view in views(cfg, owner):
            who = f"view `{view.get('class_name', '?')}` "
            own = view.get("init_params")
            if own and view_create_core(cfg, owner, view) == component:
                own = view_init_params(cfg, owner, view)
                ctor_rows += [(who, ip) for ip in own]
            if owner == component:
                method_rows += [(who, m) for m in view_methods(view)]
    rows = [
        (f"{who}init_param `{ip[0]}`", ip[11], ip[1])
        for who, ip in ctor_rows
        if len(ip) > 11
    ]
    rows += [
        (
            f"{who}method `{m.get('name', '?')}` param `{mp.get('name', '?')}`",
            mp.get("header", ""),
            mp.get("type", ""),
        )
        for who, m in method_rows
        for mp in m.get("params") or []
    ]
    return [row for row in rows if row[1]]


def records(cfg: dict, component: str) -> list[dict]:
    """The record structs *component* declares, in manifest order (gh-1405).

    A record is a C struct the AUTHOR writes in the sacred header, named here
    with its fields so jm can describe the same bytes to numpy:

    .. code-block:: toml

        [[ring.records]]
        name = "iq16_t"
        fields = [
            { name = "i", type = "int16_t" },
            { name = "q", type = "int16_t" },
        ]

    Declared ONCE and referenced by both directions — ``arg_type =
    "iq16_t[]"`` on the method that writes rows, ``record_dtype = "iq16_t"``
    on the one that reads them. That is the point: the two faces of a ring
    buffer used to restate the columns, and a restatement is what drifts.
    """
    return list(cfg.get(component, {}).get("records", []))


def record_scope(cfg: dict, component: str) -> list[dict]:
    """The records a member of *component* may name (gh-2889).

    Its own declarations (:func:`records`), scalar elements included, then
    every STRUCT record another component declares. A struct is the C type
    the author writes once, in one sacred header, and two objects returning
    it -- doppler's receiver ``status()`` and its pool's
    ``status(receiver)``, both ``async_dsss_receiver_status_t`` -- describe
    the same bytes, so the columns are read from the one declaration
    (:func:`_record.resolved`). A scalar element is an alias its component
    gives a width (gh-1404), so another component's is not in scope. A
    struct name is declared by one component only
    (:func:`shared_record_errors`), so the lookup is never ambiguous.

    >>> cfg = {"rx": {"records": [{"name": "st_t", "fields": [{}]},
    ...                           {"name": "sample", "type": "float"}]},
    ...        "pool": {"records": [{"name": "sample", "type": "double"}]}}
    >>> [(r["name"], r.get("type")) for r in record_scope(cfg, "pool")]
    [('sample', 'double'), ('st_t', None)]
    """
    own = records(cfg, component)
    names = {str(r.get("name") or "") for r in own}
    out = list(own)
    for comp in components(cfg):
        if comp == component:
            continue
        for rec in records(cfg, comp):
            name = str(rec.get("name") or "")
            if (
                isinstance(rec, dict)
                and rec.get("fields")
                and name not in names
            ):
                names.add(name)
                out.append(rec)
    return out


def resolved_methods(
    cfg: dict, component: str, rows: "list[dict] | None" = None
) -> list[dict]:
    """*component*'s method rows -- or *rows*, a view's -- each through
    :func:`_record.resolved` in the component's :func:`record_scope`.

    gh-2889. The form every face that renders a record from a method table
    reads, so a ``single`` method naming a declared struct, its own
    component's or another's, renders that declaration's columns.

    >>> cfg = {"rx": {"records": [{"name": "st_t",
    ...                            "fields": [{"name": "n", "type": "int"}]}]},
    ...        "pool": {"methods": [{"name": "status", "single": True,
    ...                              "return_type": "st_t"}]}}
    >>> resolved_methods(cfg, "pool")[0]["result_fields"]
    [{'name': 'n', 'type': 'int'}]
    """
    from . import _record

    scope = record_scope(cfg, component)
    return [
        _record.resolved(m, scope)
        for m in (methods(cfg, component) if rows is None else rows)
    ]


def resolved_functions(
    cfg: dict, module: str, rows: "list[dict] | None" = None
) -> list[dict]:
    """*module*'s function rows -- or *rows* -- each through
    :func:`_record.resolved` against every declared struct (gh-2889).

    The function twin of :func:`resolved_methods`. A module function
    belongs to no component, so its scope is every component's STRUCT
    records (``record_scope(cfg, "")``): a function returning a struct an
    object declares reads the same columns the object's methods do.

    >>> cfg = {"rx": {"records": [{"name": "st_t",
    ...                            "fields": [{"name": "n", "type": "int"}]}]},
    ...        "module": {"m": {"functions": [{"name": "f", "single": True,
    ...                                        "return_type": "st_t"}]}}}
    >>> resolved_functions(cfg, "m")[0]["result_fields"]
    [{'name': 'n', 'type': 'int'}]
    """
    from . import _record

    scope = record_scope(cfg, "")
    return [
        _record.resolved(f, scope)
        for f in (module_functions(cfg, module) if rows is None else rows)
    ]


def shared_record_errors(cfg: dict) -> "list[str]":
    """A struct record declared by two components (gh-2889).

    :func:`record_scope` puts every component's struct records in scope
    for every other, so the columns of a struct are declared once; two
    declarations of one struct are two answers, which is the drift the
    lookup exists to end. One sentence per repeat, naming both owners.

    >>> shared_record_errors({"a": {"records": [{"name": "s", "fields": [1]}]},
    ...                       "b": {"records": [{"name": "s", "fields": [1]}]}})[0][:40]
    "record 's' is declared by both 'a' and '"
    """
    owner: "dict[str, str]" = {}
    out: "list[str]" = []
    for comp in components(cfg):
        for rec in records(cfg, comp):
            if not isinstance(rec, dict) or not rec.get("fields"):
                continue
            name = str(rec.get("name") or "")
            if name in owner and owner[name] != comp:
                out.append(
                    f"record {name!r} is declared by both {owner[name]!r} and"
                    f" {comp!r}: a struct's columns are declared once, and"
                    " every member returning it reads them from there"
                    " (gh-2889). Drop one declaration."
                )
            owner.setdefault(name, comp)
    return out


def record(cfg: dict, component: str, name: str) -> dict:
    """The record *name* declared by *component*, or ``{}`` (gh-1405)."""
    for rec in records(cfg, component):
        if str(rec.get("name") or "") == name:
            return dict(rec)
    return {}


def record_names(cfg: dict, component: str) -> set[str]:
    """Every record struct name *component* declares (gh-1405)."""
    return {str(r.get("name") or "") for r in records(cfg, component)} - {""}


def extra_methods(cfg: dict, component: str) -> "list[dict]":
    """The ``[[<component>.extra_methods]]`` rows, in manifest order (gh-1997).

    A method whose CPython function the AUTHOR writes, in the object's
    ``_extra.c`` (``<comp>_ext_extra.c`` standalone,
    ``<cname>_ext_<comp>_extra.c`` in a module), and whose ``PyMethodDef``
    row, prototype, ``#include`` and stub jm generates from the row --
    gh-1190's composer key, for an ordinary object:

    .. code-block:: toml

        [[fft.extra_methods]]
        name    = "execute_ci16"
        fn      = "FFTObj_execute_ci16"
        flags   = "METH_VARARGS"
        args    = "iq: NDArray[np.int16]"
        returns = "NDArray[np.complex64]"
        doc     = "FFT of interleaved int16 I/Q."

    Manifest-only: no CLI flag spells a repeatable multi-key row, so
    ``jm apply``'s replay carries it explicitly (``_apply._object_kwargs``)
    and ``jm script`` names it in a NOTE. A view does not inherit these: its
    rows would call a function written against the parent's struct.

    Examples
    --------
    >>> extra_methods({"o": {"extra_methods": [{"name": "h", "fn": "O_h"}]}},
    ...               "o")
    [{'name': 'h', 'fn': 'O_h'}]
    >>> extra_methods({"o": {}}, "o")
    []
    """
    return [
        dict(r)
        for r in cfg.get(component, {}).get("extra_methods", []) or []
        if isinstance(r, dict)
    ]


def set_extra_methods(cfg: dict, component: str, rows: "list[dict]") -> dict:
    """Store (or clear, when *rows* is empty) *component*'s extra methods.

    The write `jm apply`'s replay makes after `add_component`, beside
    `set_destroy_spec` and for its reason: a manifest-only table the
    replayed object is created without (gh-1997).
    """
    if rows:
        cfg.setdefault(component, {})["extra_methods"] = [
            dict(r) for r in rows
        ]
    else:
        cfg.get(component, {}).pop("extra_methods", None)
    return cfg


def properties(cfg: dict, component: str) -> list[dict]:
    """Return declared Python properties for component (empty list if none)."""
    return list(cfg.get(component, {}).get("properties", []))


def add_property(cfg: dict, component: str, prop: dict) -> dict:
    """Append a property entry to the component's properties list."""
    cfg.setdefault(component, {}).setdefault("properties", []).append(prop)
    return cfg


def views(cfg: dict, component: str) -> list[dict]:
    """Return declared views for component (gh-504; [] if none).

    A *view* is a second Python class over the same generated C core: it
    shares ``<component>_state_t`` and the parent's ``_core.c``, differing
    only in its ``class_name``, its C constructor (``create_fn``), its own
    ``init_params``, and an optionally-trimmed property surface
    (``exclude_properties``). Each entry carries ``class_name`` and
    ``create_fn`` (both required), plus optional ``init_params`` (the view's
    own constructor shape; falls back to the parent's) and
    ``exclude_properties`` (a list of parent property names to omit). Views
    are a module-object feature only.
    """
    return list(cfg.get(component, {}).get("views", []))


def add_view(cfg: dict, component: str, view: dict) -> dict:
    """Append a view entry to the component's views list (gh-504)."""
    cfg.setdefault(component, {}).setdefault("views", []).append(view)
    return cfg


def view_frag_id(view: dict) -> str:
    """The id of *view*'s binding fragment, ``<cname>_ext_<id>.c`` (gh-504).

    Its lowercased ``class_name``: distinct from the parent's, whose
    fragment id is the component name, unless the class is named for an
    object of its module -- which :func:`namespace_errors` refuses
    (gh-1983). The one derivation; ``_object._view_frag_id`` reads it.

    >>> view_frag_id({"class_name": "BurstAcq"})
    'burstacq'
    """
    return str(view["class_name"]).lower()


def view_module(cfg: dict, component: str, view: dict) -> str:
    """The module whose extension registers *view*'s class (gh-2516).

    The view's own ``module`` key when it names one, else its parent's
    module -- which is where every view lived before the key existed, and
    where one without it still lives. The ONE answer to "which aggregator
    includes this view's fragment, which stub declares it, which
    ``__init__.py`` re-exports it and which extension links its parent's
    core"; every writer and reader asks it rather than assuming the
    parent's.

    The parent's C core never moves: a view in another module still
    constructs the parent's ``<stem>_state_t``. Its ``create_fn`` is
    declared and defined by :func:`view_create_core` -- the parent's core
    unless the view names one of its own module's objects (gh-2681).

    >>> cfg = {"module": {"spectral": {"objects": ["corr"]},
    ...                   "acquire": {"objects": []}}}
    >>> view_module(cfg, "corr", {"class_name": "Peek"})
    'spectral'
    >>> view_module(cfg, "corr", {"class_name": "Acq", "module": "acquire"})
    'acquire'
    """
    return view.get("module") or module_of(cfg, component)


def view_create_core(cfg: dict, component: str, view: dict) -> str:
    """The object whose ``_core`` declares and defines *view*'s
    ``create_fn`` (gh-2681).

    The view's ``create_core`` key when it names one, else *component*,
    the parent -- where every view's constructor lived before the key
    existed, and where one without it still lives. A view in another
    module (gh-2516) names an object of THAT module, so a general parent
    is not handed an application's constructor: its header would declare
    an application name, and its core would call the module that already
    depends on it. ``jm view`` refuses one that is not an object of the
    view's module, or that does not ``depends_on`` the parent with
    ``link = true`` (which is what includes the parent's header and links
    its core).

    >>> view_create_core({}, "ofdm", {"class_name": "WlanOfdm"})
    'ofdm'
    >>> view_create_core({}, "ofdm", {"class_name": "WlanOfdm",
    ...                               "create_core": "wlan"})
    'wlan'
    """
    return view.get("create_core") or component


def module_views(cfg: dict, module: str) -> "list[tuple[str, dict]]":
    """Every ``(parent, view)`` whose class *module* registers (gh-2516).

    The module's own objects' views come first, object by object in
    manifest order -- exactly the order a module has always listed them,
    so a project with no cross-module view renders byte-identically. Then
    the views other modules' objects place here, module by module.

    >>> cfg = {"module": {"spectral": {"objects": ["corr"]},
    ...                   "acquire": {"objects": ["mix"]}},
    ...        "corr": {"views": [{"class_name": "Peek"},
    ...                           {"class_name": "Acq",
    ...                            "module": "acquire"}]},
    ...        "mix": {"views": [{"class_name": "Tap"}]}}
    >>> [(p, v["class_name"]) for p, v in module_views(cfg, "acquire")]
    [('mix', 'Tap'), ('corr', 'Acq')]
    >>> [(p, v["class_name"]) for p, v in module_views(cfg, "spectral")]
    [('corr', 'Peek')]
    """
    own = module_objects(cfg, module)
    pairs = [(o, v) for o in own for v in views(cfg, o)]
    pairs += [
        (o, v)
        for m in modules(cfg)
        if m != module
        for o in module_objects(cfg, m)
        for v in views(cfg, o)
    ]
    return [(o, v) for o, v in pairs if view_module(cfg, o, v) == module]


def view_parents(cfg: dict, module: str) -> "list[str]":
    """Objects of OTHER modules that a view registered in *module* is over.

    Each one's core library, and everything that core links, must reach
    this module's extension, since the view's wrappers call its C
    functions by name (gh-2516). Empty for a module with no cross-module
    view, so the link line of every existing project is unchanged. In
    first-seen order, each parent once however many of its views live
    here.

    >>> cfg = {"module": {"spectral": {"objects": ["corr"]},
    ...                   "acquire": {"objects": []}},
    ...        "corr": {"views": [{"class_name": "A", "module": "acquire"},
    ...                           {"class_name": "B", "module": "acquire"}]}}
    >>> view_parents(cfg, "acquire"), view_parents(cfg, "spectral")
    (['corr'], [])
    """
    own = set(module_objects(cfg, module))
    out: list[str] = []
    for parent, _view in module_views(cfg, module):
        if parent not in own and parent not in out:
            out.append(parent)
    return out


def view_host_modules(cfg: dict, module: str) -> "list[str]":
    """Other modules registering a view over one of *module*'s objects.

    A view shares its parent's surface, so a change to the parent changes
    the view's binding too: regenerating *module* must regenerate these
    (gh-2516). Empty when every view stays home.

    >>> cfg = {"module": {"spectral": {"objects": ["corr"]},
    ...                   "acquire": {"objects": []}},
    ...        "corr": {"views": [{"class_name": "A", "module": "acquire"}]}}
    >>> view_host_modules(cfg, "spectral"), view_host_modules(cfg, "acquire")
    (['acquire'], [])
    """
    out: list[str] = []
    for obj in module_objects(cfg, module):
        for v in views(cfg, obj):
            m = view_module(cfg, obj, v)
            if m != module and m not in out:
                out.append(m)
    return out


def view_init_params(cfg: dict, component: str, view: dict) -> list[tuple]:
    """10-tuple init_params for a view: its own if declared, else parent's.

    A view whose ``create_fn`` takes the same arguments as the parent omits
    ``init_params`` and inherits the parent's constructor shape; one whose
    constructor differs declares its own.
    """
    own = view.get("init_params")
    if own:
        return _project_init_params(cfg, own)
    return init_params(cfg, component)


def view_ctor_inputs(cfg: dict, component: str, view: dict) -> dict:
    """What shapes the constructor a view calls, beside the state fields.

    The one list both halves of that constructor read: the binding's call
    (``_object._make_view_ctx``) and the prototype jm declares and stubs
    for it (``_view.ctors_of``). Each is keyed as
    ``_context.make_state_ctx`` names it, so the result is splatted into
    either. Two hand-written argument lists disagreed (gh-3005): the
    prototype dropped the parent's ``--array-arg``s and kept its
    ``no_ctor`` fields, which the call passes and leaves out, and the
    extension did not compile.

    A view takes its parent's ``array_args``, ``no_ctor`` fields and
    ``no_state``; its ``init_params`` are its own or the parent's
    (:func:`view_init_params`); its ``create_fn`` and ``create_why`` are
    its own.

    >>> got = view_ctor_inputs(
    ...     {"o": {"array_args": [{"name": "h", "type": "float32"}],
    ...            "state": [{"name": "k", "type": "int", "no_ctor": True}]}},
    ...     "o", {"class_name": "V", "create_fn": "o_v"})
    >>> got["array_args"], sorted(got["no_ctor_names"]), got["create_fn"]
    ([('h', 'float32')], ['k'], 'o_v')
    """
    return {
        "array_args": array_args(cfg, component),
        "no_state": is_no_state(cfg, component),
        "init_params": view_init_params(cfg, component, view),
        "no_ctor_names": no_ctor_names(cfg, component),
        "create_fn": view["create_fn"],
        # gh-2552: the view's OWN switch -- its create_fn is its own C
        # function, so the parent's create_why says nothing about it.
        "create_why": view_create_why(view),
    }


def view_init_post_parse(cfg: dict, component: str, view: dict) -> str:
    """The ``init_post_parse`` snippet a view's ``tp_init`` runs (gh-2401).

    A view's own ``init_post_parse`` when it declares one. Otherwise the
    parent's -- but only while the view inherits the parent's
    ``init_params`` (:func:`view_init_params`): then the parse is the same
    parse, and the snippet that completes it is the same snippet. A view
    that declares its own ``init_params`` parses different arguments, which
    the parent's snippet may not even name, so it runs only a snippet of
    its own.

    Examples
    --------
    >>> cfg = {"o": {"init_post_parse": "n += 1;"}}
    >>> view_init_post_parse(cfg, "o", {"class_name": "V"})
    'n += 1;'
    >>> view_init_post_parse(
    ...     cfg, "o", {"init_params": [{"name": "m", "type": "int"}]}
    ... )
    ''
    >>> view_init_post_parse(cfg, "o", {"init_post_parse": "m = 2;"})
    'm = 2;'
    """
    own = view.get("init_post_parse")
    if own:
        return own
    if view.get("init_params"):
        return ""
    return init_post_parse(cfg, component)


def view_exclude_properties(view: dict) -> set[str]:
    """Parent property names a view omits from its Python surface (gh-504)."""
    return set(view.get("exclude_properties", []))


def view_exclude_methods(view: dict) -> set[str]:
    """Parent method names a view omits from its Python surface (gh-504).

    The shared C function stays; only the view's Python-facing wrapper and its
    ``PyMethodDef`` entry are dropped, so there is no dangling symbol. Builtins
    (``step``/``steps``/``reset``) are not ``[[<comp>.methods]]`` entries and so
    are not excludable.
    """
    return set(view.get("exclude_methods", []))


def view_properties(view: dict) -> list[dict]:
    """A view's OWN properties (gh-504): entries that ADD a property the parent
    lacks, or OVERRIDE a parent property of the same name (e.g. a different
    doc). Merged over the parent's in ``_make_view_ctx``. [] if none."""
    return list(view.get("properties", []))


def view_methods(view: dict) -> list[dict]:
    """A view's OWN methods (gh-504): ADD a new method (scaffolds a shared C
    stub), OVERRIDE a parent method's doc, or — since gh-1012 — override a
    parent method's SIGNATURE under the same Python name. [] if none.

    These are the entries as written. What the view's class carries is
    `resolved_view_methods`; a reader rendering the class reads that."""
    return list(view.get("methods", []))


#: The keys a view method entry may carry and still be an OVERRIDE of a
#: member its parent already has, rather than a new method (gh-2498). The
#: doc and the refusal's message are binding text: neither changes the C
#: call, so neither needs a C function of the view's own.
VIEW_OVERRIDE_KEYS = frozenset({"name", "doc", "error_message"})


def view_member_doc_keys(cfg: dict, component: str) -> "dict[str, str]":
    """``{member: C name its doc is keyed on}`` a view may override.

    gh-2498. Every member of the parent's class a view's doc-only entry can
    name: each declared method, the built-ins whose doc the header supplies
    (``reset``, ``step``, ``steps``, the ``get_`` / ``set_`` accessors) and
    each generated ``<method>_max_out`` sizing accessor. The value is the C
    name both faces look the member's header block up by, so a view's text
    put there reaches every renderer of that member.

    ``destroy`` is a built-in but not here: its doc is jm's glue, which reads
    no header block, so an override of it could only be ignored.

    Examples
    --------
    >>> cfg = {"project": {"name": "p"},
    ...        "o": {"methods": [{"name": "run", "arg_type": "float[]",
    ...                            "variable_output": True}]}}
    >>> keys = view_member_doc_keys(cfg, "o")
    >>> keys["run"], keys["run_max_out"], keys["reset"]
    ('o_run', 'o_run_max_out', 'o_reset')
    """
    from . import _csym
    from . import _outbuf
    from ._builtins import absorbable_members

    stem = _csym.stem(cfg, component)
    keys = {
        name: f"{stem}_{name}"
        for name in absorbable_members(cfg, component) - {"destroy"}
    }
    for m in methods(cfg, component):
        sym = method_c_symbol(stem, m)
        keys[m["name"]] = sym
        # The predicate both `.pyi` generators and the binding emit the
        # accessor on; a batch method's `out=` has none (gh-2259).
        if not _truthy(m.get("batch")) and _outbuf.enabled(
            variable_output=_truthy(m.get("variable_output")),
            multi_output=bool(m.get("multi_output")),
            has_arg=m.get("arg_type", "void") != "void",
            params=list(m.get("params", [])),
        ):
            keys[f"{m['name']}_max_out"] = method_max_out_symbol(stem, m)
    return keys


def is_view_override(cfg: dict, component: str, entry: dict) -> bool:
    """Whether a view method *entry* overrides a member rather than adds one.

    gh-2498. True when the entry calls no C function of its own (no ``fn``)
    and either names a declared parent method -- the gh-504 doc override,
    whether written as ``name`` + ``doc`` or as a full copy of the parent's
    entry -- or carries only `VIEW_OVERRIDE_KEYS` and names a generated
    member (`view_member_doc_keys`). Before this, the second kind was read
    as a NEW method: ``reset`` with a ``doc`` became ``reset() -> complex``
    and `apply` rewrote the header's ``<stem>_reset`` declaration to match.

    Examples
    --------
    >>> cfg = {"project": {"name": "p"}, "o": {"methods": [{"name": "run"}]}}
    >>> is_view_override(cfg, "o", {"name": "run", "doc": "D."})
    True
    >>> is_view_override(cfg, "o", {"name": "reset", "doc": "D."})
    True
    >>> is_view_override(cfg, "o", {"name": "reset", "arg_type": "int"})
    False
    >>> is_view_override(cfg, "o", {"name": "run", "fn": "o_run_1d"})
    False
    """
    if entry.get("fn"):
        return False
    name = entry.get("name")
    if name in {m["name"] for m in methods(cfg, component)}:
        return True
    return set(entry) <= VIEW_OVERRIDE_KEYS and name in view_member_doc_keys(
        cfg, component
    )


def resolved_view_methods(cfg: dict, component: str, view: dict) -> list[dict]:
    """The method entries a view's class renders from its OWN declarations.

    gh-2498. `view_methods` is what the view wrote; this is what it means:

    - an override of a declared parent method is the PARENT's entry with
      the view's keys over it, so ``name`` + ``doc`` keeps the parent's
      signature and C call, and ``error_message`` changes only the message;
    - an override of a generated member (``reset``, ``<m>_max_out``) is no
      method entry at all. Its doc reaches the class through the member's
      header block (`_stubs.view_doc_blocks`), and the member itself stays
      the built-in's;
    - anything else (an added method, a ``fn`` signature override) is as
      written.

    Both faces read this -- the binding (`_object._make_view_ctx`) and the
    stub (`_stubs.view_overlay`) -- so neither can take an override for a
    new method while the other does not.

    Examples
    --------
    >>> cfg = {"project": {"name": "p"},
    ...        "o": {"methods": [{"name": "run", "arg_type": "int"}]}}
    >>> view = {"methods": [{"name": "run", "doc": "D."},
    ...                     {"name": "reset", "doc": "R."}]}
    >>> resolved_view_methods(cfg, "o", view)
    [{'name': 'run', 'arg_type': 'int', 'doc': 'D.'}]
    """
    parents = {m["name"]: m for m in methods(cfg, component)}
    out: list[dict] = []
    for m in view_methods(view):
        if not is_view_override(cfg, component, m):
            out.append(m)
        elif m["name"] in parents:
            out.append({**parents[m["name"]], **m})
    return out


def method_c_symbol(stem: str, entry: dict) -> str:
    """The C function a method entry binds.

    ``fn`` when declared (gh-805 §A2), else the derived ``<stem>_<name>``.
    One derivation, because a view signature override is defined by having a
    *different* one and two spellings of "which symbol" would decide that
    differently.

    *stem* is the object's C symbol stem -- ``_csym.stem(cfg, comp)``, or a
    render context's ``csym`` (gh-1591) -- not its component name: the two
    are equal until a project prefixes its symbols, and a derived name must
    follow the prefix while an authored ``fn`` never does.

    >>> method_c_symbol("psd", {"name": "sfdr"})
    'psd_sfdr'
    >>> method_c_symbol("psd", {"name": "sfdr", "fn": "psd_spur_free"})
    'psd_spur_free'
    """
    return entry.get("fn") or f"{stem}_{entry['name']}"


def method_max_out_symbol(stem: str, entry: dict) -> str:
    """The C capacity function a method entry's binding sizes its output by.

    gh-2680. ``max_out_fn`` when declared, else the derived
    ``<method C symbol>_max_out`` -- the method's resolved symbol
    (`method_c_symbol`, so an authored ``fn`` carries its own stem) with
    ``_max_out`` appended. The ONE spelling: the binding's call, both
    ``.pyi`` writers, the sacred header's prototype, the ``_core.c`` stub,
    apply's additive header refresh, ``status`` and the doc lookup of the
    Python ``<method>_max_out`` accessor all ask this, and
    ``tests/test_gh2680_max_out_fn.py`` refuses a hand-spelled derivation
    anywhere else.

    An authored ``max_out_fn`` is treated like an authored ``fn``: it is
    called as written, never prefixed (gh-1591), and no second symbol is
    derived beside it. The Python accessor keeps its name,
    ``<method>_max_out``, whatever this answers.

    >>> method_max_out_symbol("psd", {"name": "scan"})
    'psd_scan_max_out'
    >>> method_max_out_symbol("psd", {"name": "scan", "fn": "psd_scan_why"})
    'psd_scan_why_max_out'
    >>> method_max_out_symbol(
    ...     "psd",
    ...     {"name": "scan", "fn": "psd_scan_why",
    ...      "max_out_fn": "psd_scan_max_out"},
    ... )
    'psd_scan_max_out'
    """
    return entry.get("max_out_fn") or f"{method_c_symbol(stem, entry)}_max_out"


def max_out_fn_why_not(m: dict, what: str) -> str:
    """Why *m*'s ``max_out_fn`` cannot be honoured, or ``""`` (gh-2680).

    Asked by the manifest loader, so every command refuses the same
    declarations -- `jm method` included, which gh-1867's undo leaves the
    tree untouched for. Each refusal is a key that would otherwise be
    stored and then called by nothing, or emitted as a call that does not
    compile:

    - the method has no capacity function. Only a ``variable_output``
      method (not a ``borrow``, which lends memory it does not size, nor a
      ``batch``, whose output is its input's length) and a list of records
      (gh-2184) ask one.
    - the value is not a C identifier: it is emitted as a call.

    Examples
    --------
    >>> ok = {"variable_output": True, "max_out_fn": "f_cap"}
    >>> max_out_fn_why_not(ok, "m")
    ''
    >>> "no capacity" in max_out_fn_why_not({"max_out_fn": "f_cap"}, "m")
    True
    >>> "C function name" in max_out_fn_why_not(
    ...     {**ok, "max_out_fn": "1x"}, "m")
    True
    """
    fn = m.get("max_out_fn")
    if not fn:
        return ""
    from . import _record
    from ._borrow import _is_c_identifier

    sized = (
        _truthy(m.get("variable_output"))
        and not _truthy(m.get("borrow"))
        and not _truthy(m.get("batch"))
    )
    if not (sized or _record.is_record_list(m)):
        return (
            f"{what}: max_out_fn '{fn}' names the capacity function the "
            "binding sizes its output by, and this method has no capacity "
            "to ask: only a variable_output method and a list of records "
            "call one. Drop max_out_fn."
        )
    if not isinstance(fn, str) or not _is_c_identifier(fn):
        return (
            f"{what}: max_out_fn {fn!r} is not a C function name; it is "
            "emitted as a call in the generated binding."
        )
    return ""


def max_out_args_why_not(m: dict, what: str) -> str:
    """Why *m*'s ``max_out_args`` cannot be honored, or ``""`` (gh-3171).

    Beside `max_out_fn_why_not`, and asked where it is. Refused:

    - a method that has no ``<fn>_max_out()`` jm declares: only a
      ``variable_output`` one that is neither a ``borrow`` nor a ``batch``;
    - anything but a list of the method's own param names, each once, in
      the order the method takes them -- the one order in which a param
      with a default can follow the ones without;
    - the array whose length already is the count, and an ``out`` param,
      which the call writes.

    Examples
    --------
    >>> m = {"variable_output": True, "max_out_args": ["ctrl"], "params": [
    ...     {"name": "x", "type": "float[]"},
    ...     {"name": "ctrl", "type": "double"}]}
    >>> max_out_args_why_not(m, "m")
    ''
    >>> max_out_args_why_not({**m, "max_out_args": ["rate"]}, "m")
    "m: max_out_args names 'rate', which is not a parameter of this method (x, ctrl)."
    >>> "already" in max_out_args_why_not({**m, "max_out_args": ["x"]}, "m")
    True
    """
    if "max_out_args" not in m:
        return ""
    from . import _outbuf
    from ._types import param_writable

    names = m["max_out_args"]
    if not isinstance(names, list) or not all(
        isinstance(n, str) for n in names
    ):
        return (
            f"{what}: max_out_args is a list of parameter names, "
            'for example ["ctrl"].'
        )
    if max_out_arity({**m, "max_out_args": []}) is None:
        return (
            f"{what}: max_out_args names what the capacity function is "
            "given, and only a variable_output method has one. Drop "
            "max_out_args."
        )
    params = [p for p in m.get("params") or [] if isinstance(p, dict)]
    known = [str(p.get("name")) for p in params]
    has_arg = str(m.get("arg_type", "void") or "void") != "void"
    count = _outbuf.sizing_param(has_arg, params)
    for n in names:
        if n not in known:
            have = f" ({', '.join(known)})" if known else ", which takes none"
            return (
                f"{what}: max_out_args names '{n}', which is not a "
                f"parameter of this method{have}."
            )
        if count is not None and n == count["name"]:
            return (
                f"{what}: max_out_args names '{n}', whose length the "
                "capacity function already gets as its count. Leave it out."
            )
        if param_writable(params[known.index(n)]):
            return (
                f"{what}: max_out_args names '{n}', an out parameter: the "
                "call writes it, so it cannot size the call."
            )
    if names != [n for n in known if n in names]:
        return (
            f"{what}: max_out_args lists each parameter once, in the order "
            "the method takes them: "
            f"{[n for n in known if n in names]}."
        )
    return ""


def first_array_guess_errors(cfg: dict) -> "list[str]":
    """Every output whose length would be the first of several arrays'.

    gh-3081. A module function's ``out_type`` and a method's fixed
    ``out_type`` are allocated by the binding and filled by C that is
    never told their length. With two or more array params and nothing
    declaring it, that length was the first array's: a guess, wrong
    silently either way. `_outbuf.guess_why_not` is the one predicate --
    asked here, at load, so ``apply`` refuses the row before it renders,
    and by ``jm function``, ``jm method`` and the binding through
    `_outbuf.length_why_not`.

    Examples
    --------
    >>> a = {"name": "a", "type": "float[]"}
    >>> b = {"name": "b", "type": "float[]"}
    >>> cfg = {"module": {"m": {"functions": [
    ...     {"name": "f", "out_type": "float", "params": [a, b]}]}}}
    >>> first_array_guess_errors(cfg)[0].split(" takes")[0]
    "[[module.m.functions]] function 'f'"
    >>> cfg = {"o": {"methods": [
    ...     {"name": "g", "out_type": "float", "params": [a, b]}]}}
    >>> first_array_guess_errors(cfg)[0].split(" takes")[0]
    "[[o.methods]] method 'o.g'"
    >>> cfg = {"o": {"methods": [{"name": "g", "out_type": "float",
    ...     "arg_type": "float[]", "params": [b]}]}}
    >>> first_array_guess_errors(cfg)
    []
    """
    from . import _outbuf
    from ._method import result_shape
    from ._render import out_guess_why_not

    errors: list[str] = []
    for mid in modules(cfg):
        for fn in module_functions(cfg, mid):
            if isinstance(fn, dict):
                why = out_guess_why_not(fn)
                if why:
                    errors.append(f"[[module.{mid}.functions]] {why}")
    for table, m in declared_methods(cfg):
        # The fixed shape's `out_type` branch (`make_methods_ctx`): every
        # other shape reads its output length from something else.
        if (
            not m.get("out_type")
            or result_shape(m) != "fixed"
            or _truthy(m.get("error_negative"))
        ):
            continue
        arg_type = str(m.get("arg_type") or "void")
        comp = table.split(".")[0]
        why = _outbuf.guess_why_not(
            f"method '{comp}.{m.get('name', '?')}'",
            _outbuf.method_sizing(arg_type, list(m.get("params") or [])),
            out_type=str(m["out_type"]),
            block_input=arg_type.endswith("[]"),
            method=True,
        )
        if why:
            errors.append(f"[[{table}]] {why}")
    return errors


def _max_out_fn_errors(cfg: dict) -> "list[str]":
    """Every ``max_out_fn`` / ``max_out_args`` no binding would call.

    gh-2680, gh-3171: `max_out_fn_why_not` and `max_out_args_why_not` over an object's methods and its views', the two
    tables whose methods `make_methods_ctx` renders -- the
    `_consumed_fn_errors` shape.

    >>> _max_out_fn_errors({"o": {"methods": [{"name": "a",
    ...                                         "max_out_fn": "c"}]}})[0][:20]
    "[[o.methods]] 'a': m"
    """
    errors: list[str] = []
    for comp in components(cfg):
        # gh-2974: `components` yields tables only, so no guard here.
        rows = [(f"[[{comp}.methods]]", m) for m in methods(cfg, comp)]
        rows += [
            (f"[[{comp}.views]] {v.get('class_name', '?')!r} method", m)
            for v in views(cfg, comp)
            if isinstance(v, dict)
            for m in view_methods(v)
        ]
        for where, m in rows:
            if isinstance(m, dict):
                what = f"{where} {m.get('name', '?')!r}"
                for why in (
                    max_out_fn_why_not(m, what),
                    max_out_args_why_not(m, what),
                ):
                    if why:
                        errors.append(why)
        if not errors:
            errors += max_out_arity_clashes(cfg, comp)
    return errors


def _capacity_rows(
    cfg: dict, component: str
) -> "list[tuple[dict, str | None]]":
    """``(method entry, view class or None)`` for every method of
    *component* that names its own C symbols: its methods, and each view's
    method that is not an override of one of them (gh-2498: an override
    carries the parent's symbols, so it adds no capacity of its own)."""
    rows: "list[tuple[dict, str | None]]" = [
        (m, None) for m in methods(cfg, component) if isinstance(m, dict)
    ]
    for v in views(cfg, component):
        if not isinstance(v, dict):
            continue
        for m in view_methods(v):
            if isinstance(m, dict) and not is_view_override(cfg, component, m):
                rows.append((m, v.get("class_name")))
    return rows


def max_out_symbols(cfg: dict, component: str) -> "frozenset[str]":
    """Every capacity function *component*'s methods resolve to (gh-2680).

    `method_max_out_symbol` over its methods and its views' own methods:
    the names the header scans (`_docstring.scan_max_out_arity` and its
    peers) read a declaration under. Handed the names rather than
    recognising a ``_max_out`` suffix, because a named capacity function
    need not carry one.

    >>> cfg = {"project": {"name": "p"},
    ...        "o": {"methods": [{"name": "a"},
    ...                          {"name": "b", "max_out_fn": "o_cap"}]}}
    >>> sorted(max_out_symbols(cfg, "o"))
    ['o_a_max_out', 'o_cap']
    """
    from . import _csym

    st = _csym.stem(cfg, component)
    return frozenset(
        method_max_out_symbol(st, m)
        for m, _view in _capacity_rows(cfg, component)
        if m.get("name")
    )


def max_out_arity(m: dict) -> "str | None":
    """The parameters a method's binding calls its capacity function with.

    gh-2680. ``"(state, size_t n_in)"``, ``"(state, size_t x_len)"``,
    ``"(state, size_t n)"`` or ``"(state)"`` for a ``variable_output``
    method -- gh-607's count, mirroring the kernel's, from the one
    builder the stub and prototype use (`_method._max_out_count_param`).
    ``None`` for a method that calls none, and for a list of records,
    whose call follows whatever the header declares (gh-2184), so any
    arity serves it.

    >>> max_out_arity({"variable_output": True, "arg_type": "float[]"})
    '(state, size_t n_in)'
    >>> max_out_arity({"variable_output": True, "arg_type": "void",
    ...                "params": [{"name": "k", "type": "int"}]})
    '(state)'
    >>> max_out_arity({"arg_type": "float"}) is None
    True
    """
    if (
        not _truthy(m.get("variable_output"))
        or _truthy(m.get("borrow"))
        or _truthy(m.get("batch"))
    ):
        return None
    from ._method import _max_out_count_param, _max_out_extra_decl

    params = list(m.get("params") or [])
    decl, _name = _max_out_count_param(
        str(m.get("arg_type", "void") or "void"),
        params,
        _truthy(m.get("no_count")),
    )
    extra = _max_out_extra_decl(params, m.get("max_out_args"))  # gh-3171
    return f"(state{decl}{extra})"


def _param_types(arity: str) -> "tuple[str, ...]":
    """The parameter types of a `max_out_arity` spelling, names dropped.

    >>> _param_types("(state, size_t n_in)"), _param_types("(state)")
    (('state', 'size_t'), ('state',))
    """
    return tuple(
        p.strip().rsplit(None, 1)[0] if " " in p.strip() else p.strip()
        for p in arity.strip("()").split(",")
    )


def max_out_arity_clashes(cfg: dict, component: str) -> "list[str]":
    """Methods sharing one capacity function at different arities.

    gh-2680. ``max_out_fn`` lets two methods of one object name the same
    capacity function, or one name a sibling's derived ``<sym>_max_out``.
    That is the point of the key when both call it alike; when one calls
    it with a count and the other with the state alone, the header can
    declare only one of them and the other's call does not compile --
    while ``status --check`` sees nothing wrong. Refused instead, naming
    both methods and the parameters each would pass -- by the loader, so
    every command refuses it, and `jm method` before anything it wrote
    persists (gh-1867's undo).

    >>> cfg = {"project": {"name": "p"}, "o": {"methods": [
    ...     {"name": "a", "variable_output": True, "arg_type": "float[]",
    ...      "max_out_fn": "o_cap"},
    ...     {"name": "b", "variable_output": True, "arg_type": "void",
    ...      "params": [{"name": "k", "type": "int"}],
    ...      "max_out_fn": "o_cap"}]}}
    >>> print(max_out_arity_clashes(cfg, "o")[0])  # doctest: +ELLIPSIS
    o.a() and o.b() share the capacity function `o_cap`, but o.a() calls \
it as o_cap(state, size_t n_in) and o.b() as o_cap(state)...
    """
    from . import _csym

    st = _csym.stem(cfg, component)
    rows = _capacity_rows(cfg, component)

    def label(m: dict, view: "str | None") -> str:
        who = component if view is None else f"{component}'s view {view}"
        return f"{who}.{m.get('name', '?')}()"

    first: "dict[str, tuple[str, str]]" = {}
    out: list[str] = []
    for m, view in rows:
        arity = max_out_arity(m)
        if arity is None or not m.get("name"):
            continue
        sym = method_max_out_symbol(st, m)
        if sym not in first:
            first[sym] = (label(m, view), arity)
            continue
        other, other_arity = first[sym]
        # The parameter TYPES decide whether one prototype serves both
        # calls; the count's name (`n_in`, `x_len`, `n`) is each method's
        # own and the header's choice.
        if _param_types(other_arity) != _param_types(arity):
            out.append(
                f"{other} and {label(m, view)} share the capacity function"
                f" `{sym}`, but {other} calls it as {sym}{other_arity} and"
                f" {label(m, view)} as {sym}{arity}: the header can declare"
                " only one. Give one of them its own max_out_fn, or make"
                " their shapes agree."
            )
    return out


def varargs_core_c(object_name: str, method_name: str) -> str:
    """The FILE a varargs method's body lives in: ``<obj>_<method>_core.c``.

    A file stem stays the object's NAME, never its C symbol stem (gh-1591):
    under ``c_prefix = "p"`` the binder inside it is ``p_g_configure`` while
    the file is still ``g_configure_core.c``. One spelling for both
    directions -- the writer that creates the file and every reader that
    names it (the ``_ext.c`` comment, a module's ``Python3_add_library``
    sources, a standalone object's CMake splice). The module reader once
    built the name from the C symbol instead, and a prefixed module could
    not configure (gh-1881).

    >>> varargs_core_c("fir", "mix")
    'fir_mix_core.c'
    """
    return f"{object_name}_{method_name}_core.c"


def view_signature_override_members(
    cfg: dict, component: str, view: dict
) -> "list[str]":
    """Members of *view* whose binding jm owns and must re-render.

    A gh-1012 signature override reuses a Python name the view already has a
    wrapper for — the one inherited from the parent, converting the parent's
    dtype and calling the parent's symbol. Regeneration preserves an existing
    body on the assumption it is hand-written (gh-770), which is correct
    everywhere else and wrong here: that body is glue jm emitted for a
    signature the manifest no longer describes, so preserving it silently
    keeps the very binding gh-1011 was filed about.

    Derived from the manifest rather than passed in by whichever command
    happened to notice, because `jm method --view`, `jm apply` and any later
    path must all reach the same answer — the peer split that made the
    incremental path disagree with `apply` while this was threaded by hand.
    """
    parents = {m["name"] for m in methods(cfg, component)}
    return [
        m["name"]
        for m in view_methods(view)
        # gh-1951: and `reset`, whose wrapper the view inherits built in.
        if (m["name"] in parents or m["name"] == "reset") and m.get("fn")
    ]


def view_warnings(view: dict) -> list[dict]:
    """A view's OWN post-construction warnings (gh-509; [] if none).

    Same shape as ``[[<comp>.warnings]]`` (gh-481) but scoped to one view, so
    a second front door over the shared core (e.g. ``BurstAcquisition``) can
    surface its own ``PyErr_WarnEx`` on a bool field of the shared state
    struct — the view carries no parent warnings of its own, so this is the
    only source for its ``init_warn_block``.
    """
    return list(view.get("warnings", []))


def view_create_error(cfg: dict, component: str, view: dict) -> str:
    """A view's create()-failure category, INHERITING the parent's (gh-580).

    Unlike `view_warnings` — where a view carries no parent warnings, so an
    undeclared view warns about nothing — a view and its parent construct the
    *same* object through different C constructors. The parent's translation is
    therefore almost always right for the view too, and inheriting it is what
    makes the common case correct with no extra declaration.

    That matters because a view exists precisely when the constructor takes
    different, usually *more*, parameters: ``RateConverter_create(rate,
    compensate)`` has two ways to be handed something invalid,
    ``RateConverter_create_matched(rate, compensate, pulse, beta, span,
    pulse_sps, num_phases)`` has seven. Before gh-580 the flavor was the only
    constructor that could not have a translation, so every failure on the
    class that needed it most surfaced as the blanket ``MemoryError`` that
    gh-482 exists to replace.

    Resolution is per key, with `view_create_error_message` as the sibling: a
    view declaring only a message refines the wording under the parent's
    category, and one declaring only a category reuses the parent's text. As at
    the object level, a message without a category is inert — `make_errors_ctx`
    renders the undeclared block whenever the category is empty.
    """
    if "create_error" in view:
        return view["create_error"]
    return create_error(cfg, component)


def view_create_error_message(cfg: dict, component: str, view: dict) -> str:
    """Message paired with `view_create_error`, inherited the same way."""
    if "create_error_message" in view:
        return view["create_error_message"]
    return create_error_message(cfg, component)


def set_view_create_error(
    cfg: dict, component: str, class_name: str, category: str, message: str
) -> dict:
    """Declare a view's OWN create()-failure translation (gh-580).

    Mirrors `set_create_error` at the object level and `add_view_warning`'s
    view targeting. Re-running replaces rather than accumulates: one failure
    channel, one translation.
    """
    view = _find_view(cfg, component, class_name)
    if view is None:
        raise KeyError(f"no view {class_name!r} on component {component!r}")
    view["create_error"] = category
    view["create_error_message"] = message
    return cfg


def add_view_warning(
    cfg: dict, component: str, class_name: str, warning: dict
) -> dict:
    """Add/replace a warning on the named view (gh-509).

    Idempotent on ``(condition, after)`` — a re-declared warning replaces the
    existing entry rather than emitting a duplicate ``if`` guard, matching
    ``_warning.run``'s object-level behaviour so ``jm apply`` replay is stable.
    """
    view = _find_view(cfg, component, class_name)
    if view is None:
        raise KeyError(f"no view {class_name!r} on {component!r}")
    existing = view.setdefault("warnings", [])
    for i, w in enumerate(existing):
        if w.get("condition") == warning["condition"] and w.get(
            "after", "__init__"
        ) == warning.get("after", "__init__"):
            existing[i] = warning
            return cfg
    existing.append(warning)
    return cfg


def _find_view(cfg: dict, component: str, class_name: str) -> dict | None:
    """The view entry on *component* whose ``class_name`` matches, else None."""
    for v in views(cfg, component):
        if v.get("class_name") == class_name:
            return v
    return None


def add_view_property(
    cfg: dict, component: str, class_name: str, prop: dict
) -> dict:
    """Append a property to the named view's own list (gh-504)."""
    view = _find_view(cfg, component, class_name)
    if view is None:
        raise KeyError(f"no view '{class_name}' on object '{component}'")
    view.setdefault("properties", []).append(prop)
    return cfg


def add_view_method(
    cfg: dict, component: str, class_name: str, method: dict
) -> dict:
    """Append a method to the named view's own list (gh-504)."""
    view = _find_view(cfg, component, class_name)
    if view is None:
        raise KeyError(f"no view '{class_name}' on object '{component}'")
    view.setdefault("methods", []).append(method)
    return cfg


# Python's built-in warning categories (gh-481). Each name maps 1:1 onto a
# ``PyExc_<name>`` symbol in the C API, so the codegen interpolates the name
# directly. This frozenset is what keeps a typo out of the generated C, where
# it would surface as an undeclared-identifier compile error in the user's
# build rather than as a jm diagnostic.
WARNING_CATEGORIES = frozenset(
    {
        "Warning",
        "UserWarning",
        "DeprecationWarning",
        "PendingDeprecationWarning",
        "RuntimeWarning",
        "FutureWarning",
        "SyntaxWarning",
        "ImportWarning",
        "UnicodeWarning",
        "BytesWarning",
        "ResourceWarning",
    }
)


def warnings(cfg: dict, component: str) -> list[dict]:
    """Return declared post-construction warnings (gh-481; [] if none).

    Each entry carries ``after`` (today always ``__init__``), ``condition``
    (a bool-valued field on the state struct), ``category`` (a name from
    `WARNING_CATEGORIES`) and ``message``.
    """
    return list(cfg.get(component, {}).get("warnings", []))


def add_warning(cfg: dict, component: str, warning: dict) -> dict:
    """Append a warning entry to the component's warnings list."""
    cfg.setdefault(component, {}).setdefault("warnings", []).append(warning)
    return cfg


# Python exception classes a create() failure may be reported as (gh-482).
# Same 1:1 ``PyExc_<name>`` mapping as `WARNING_CATEGORIES`, and the same
# reason for existing: a typo here would otherwise reach the user's compiler
# as an undeclared identifier rather than a jm diagnostic.
ERROR_CATEGORIES = frozenset(
    {
        "Exception",
        "ValueError",
        "TypeError",
        "RuntimeError",
        "MemoryError",
        "OverflowError",
        "ArithmeticError",
        "ZeroDivisionError",
        "FloatingPointError",
        "IndexError",
        "KeyError",
        "BufferError",
        "NotImplementedError",
        "OSError",
        # gh-1418: the two a borrow's status table needs, and the two no
        # other shape had a use for. `EOFError` is the END of a stream --
        # what a consumer loop CATCHES, which a blanket `ValueError` turned
        # into a failure. `KeyboardInterrupt` is a `BaseException` and not
        # an `Exception`, deliberately: `except Exception` must not swallow
        # a Ctrl-C, and `PyExc_KeyboardInterrupt` maps 1:1 here like the
        # rest.
        "EOFError",
        "KeyboardInterrupt",
        # gh-2538: what a property raises when its value does not exist in
        # the object's configuration -- the exception `getattr` with a
        # default and `hasattr` already treat as "no such attribute".
        "AttributeError",
    }
)


def create_error(cfg: dict, component: str) -> str:
    """Exception class for a ``create()`` failure (gh-482; "" if undeclared).

    Undeclared means the generated glue keeps its historical blanket
    ``MemoryError``, so existing projects are untouched.
    """
    return cfg.get(component, {}).get("create_error", "")


def create_error_message(cfg: dict, component: str) -> str:
    """Message paired with `create_error` ("" if undeclared)."""
    return cfg.get(component, {}).get("create_error_message", "")


def set_create_error(
    cfg: dict, component: str, category: str, message: str
) -> dict:
    """Declare how this component's ``create()`` failure reports to Python.

    Scalars rather than a table array (contrast ``[[<comp>.warnings]]``):
    ``create()`` has exactly one failure channel — a NULL return — so there is
    exactly one translation to declare. See `_context._diagnostics` for why
    that channel can't distinguish reasons without changing the C API.
    """
    cfg.setdefault(component, {})["create_error"] = category
    cfg[component]["create_error_message"] = message
    return cfg


def state_vars(cfg: dict, component: str) -> list[tuple[str, str, str]]:
    # `default` is optional in a hand-written entry -- the writer below omits
    # it when absent -- and takes the value `--state name:type` would.
    return [
        (s["name"], s["type"], s.get("default", _T.state_default(s["type"])))
        for s in cfg.get(component, {}).get("state", [])
        if not _truthy(s.get("opaque"))
    ]


def opaque_fields(cfg: dict, component: str) -> list[tuple[str, str]]:
    """State entries flagged ``opaque = true`` — pointer or handle fields
    emitted into the struct verbatim with no auto-getter/setter, no kwlist
    entry, and no create/reset assignments.  Lifecycle is the user's
    responsibility via ``create_impl`` / ``destroy_impl``."""
    return [
        (s["name"], s["type"])
        for s in cfg.get(component, {}).get("state", [])
        if _truthy(s.get("opaque"))
    ]


def state_docs(cfg: dict, component: str) -> "dict[str, str]":
    """``{state field: its manifest doc}`` for *component* (gh-1493).

    `doc` on a ``[[<obj>.state]]`` row was accepted and read by nothing, so a
    constructor's Parameters entry for the field said only ``<name> state
    variable.``. The class docstring's builders read it from the manifest
    they are handed, which is the real one on every face -- measured: the
    replay needs no copy of it (sabotaging one changed no output).

    Examples
    --------
    >>> state_docs({"g": {"state": [{"name": "k", "doc": "Gain."},
    ...                             {"name": "n"}]}}, "g")
    {'k': 'Gain.'}
    """
    return {
        str(s["name"]): str(s["doc"])
        for s in cfg.get(component, {}).get("state", [])
        if s.get("doc") and not _truthy(s.get("opaque"))
    }


def state_str_hints(cfg: dict, component: str) -> "dict[str, str]":
    """``{state field: its str_hint}`` for *component* (gh-1761).

    An array state field's ``set_<name>`` converts its argument through
    gh-1700's ``jm_array_arg``, like any array param, and a ``str_hint`` on
    the ``[[<obj>.state]]`` row opts it in to refusing a ``str`` with that
    hint appended (gh-1824). Each value is read through `_coerce.str_hint`, the one reader
    every array face shares; `_coerce.str_hint_errors` has already refused
    one that could never be shown. Fields declaring none are absent.

    Examples
    --------
    >>> state_str_hints({"g": {"state": [
    ...     {"name": "w", "type": "uint8_t[8]", "str_hint": "use bits()"},
    ...     {"name": "n", "type": "int"}]}}, "g")
    {'w': 'use bits()'}
    """
    from ._coerce import str_hint

    return {
        str(s["name"]): str_hint(s)
        for s in cfg.get(component, {}).get("state", [])
        if str_hint(s) and not _truthy(s.get("opaque"))
    }


def no_ctor_names(cfg: dict, component: str) -> frozenset[str]:
    """Names of non-opaque state entries flagged ``no_ctor = true``.

    These fields appear in the struct, have auto-getter/setter, and are
    included in reset_assignments — but are NOT exposed as constructor
    parameters.  The C create() signature omits them; they are
    silently initialised to their TOML default inside create_assignments
    (or inside create_impl if the user overrides it)."""
    return frozenset(
        s["name"]
        for s in cfg.get(component, {}).get("state", [])
        if _truthy(s.get("no_ctor")) and not _truthy(s.get("opaque"))
    )


def controllable_state_vars(
    cfg: dict, component: str
) -> list[tuple[str, str]]:
    """Non-opaque state entries flagged ``controllable = true``.

    A controllable state var becomes an optional, keyword-capable per-call
    override on the object's ``steps()``: ``obj.steps(x, gain=2.0)`` uses the
    supplied value for that block, while omitting it reads ``self->gain``.
    The override is non-persistent (it does not mutate the field).  Returns
    ``(name, ctype)`` pairs in declaration order — the order in which the C
    ``<comp>_steps()`` signature and the kwlist append them."""
    return [
        (s["name"], s["type"])
        for s in cfg.get(component, {}).get("state", [])
        if _truthy(s.get("controllable")) and not _truthy(s.get("opaque"))
    ]


def controllable_names(cfg: dict, component: str) -> frozenset[str]:
    """Names of state entries flagged ``controllable = true``.

    The round-trip key threaded through generation so ``jm apply`` /
    ``jm regenerate`` re-persist the flag (mirrors :func:`no_ctor_names`)."""
    return frozenset(n for n, _ in controllable_state_vars(cfg, component))


def schema_version(cfg: dict) -> int:
    """Return the project's schema version (1 for pre-schema projects)."""
    return int(cfg.get("project", {}).get("schema", 1))


def set_schema_version(cfg: dict, version: int) -> dict:
    """Set the schema version in-place and return cfg."""
    cfg.setdefault("project", {})["schema"] = str(version)
    return cfg


def jm_cli_version() -> str:
    """The running just-makeit version (best-effort; 'unknown' if unknown).

    A reader of ``just_makeit.__version__``, not a second lookup: that name
    resolves through ``importlib.metadata`` once and caches only a success
    (gh-764, gh-1166), so this costs a lookup per process instead of one per
    call. It used to call ``importlib.metadata.version`` itself on every
    call, and every mutating command stamps the manifest with it (gh-1374).
    Once the suite drove the CLI in-process (#1395), that meant thousands of
    lookups in one long-lived process -- and on Python 3.9, whose
    ``importlib.metadata`` has no path cache, each one scanned every
    ``sys.path`` entry. That is most of why the 3.9 leg ran 3x the 3.12 one.
    """
    try:
        import just_makeit

        return just_makeit.__version__
    except Exception:
        return "unknown"


def jm_version(cfg: dict) -> str:
    """The just-makeit version that last generated/applied this project.

    Empty string for projects created before the `jm_version` stamp (gh-183).
    """
    return cfg.get("project", {}).get("jm_version", "")


def set_jm_version(cfg: dict, ver: str) -> dict:
    """Record the generating just-makeit version in-place; return cfg."""
    cfg.setdefault("project", {})["jm_version"] = ver
    return cfg


def record_applied(
    root: Path,
    cfg: dict,
    renumbered_on_purpose: "frozenset[str]" = frozenset(),
) -> "list[str]":
    """Record in the manifest what this `apply` placed (gh-2459).

    The one writer of `_incpath`'s :data:`~_incpath.APPLIED_LAYOUT` and
    :data:`~_incpath.APPLIED_PACKAGE`, from which every later former place
    is computed (`_incpath.applied`):

    - ``[project] applied_layout``: *cfg*'s layout, written only when it is
      not ``flat`` and removed when it is, so a flat project's manifest is
      what it has always been;
    - ``[module.X] applied_package``, in the file that declares the module:
      the package it was placed under, for each module while the layout is
      ``nested`` -- its own path when it declares none, because the key's
      absence means "never placed" (`_incpath.unplaced`) -- and removed in
      every other layout, where a package moves nothing;
    - ``[module.X] applied_objects`` beside it: the members placed in that
      package, under ``nested`` only -- where a member's source directory is
      its module's, not the flat ``native/src/<name>`` -- so a member
      declared since is not taken as placed (`_incpath.placed`);
      An object of a ``no_generate`` module is not one `apply` places, so
      it is never added (gh-3003): the files are the author's, and a record
      claiming them would let jm write there once the key is dropped;
    - ``[module.X] applied_reexports`` (:data:`APPLIED_REEXPORTS`), in
      every layout: the ``reexports`` submodules whose import this `apply`
      rendered into the module's ``__init__.py``, removed when there are
      none. A later `apply` drops the import of a submodule on this record
      that the manifest no longer declares (gh-2608) -- the record, not the
      line's shape, is the proof the line is jm's.

    Surgical line edits, as :func:`stamp_jm_version` makes, so nothing
    else in any file changes. Called by a full `apply` after its last
    refusal, once every move and render has landed. Returns one line per
    key written or removed; updates *cfg* in place too.
    """
    from . import _incpath as INC

    notes: "list[str]" = []
    now = INC.layout(cfg)
    project = cfg.setdefault("project", {})
    want = None if now == INC.LAYOUTS[0] else now
    if project.get(INC.APPLIED_LAYOUT) != want:
        _set_table_key(root / FILENAME, r"project", INC.APPLIED_LAYOUT, want)
        if want is None:
            project.pop(INC.APPLIED_LAYOUT, None)
        else:
            project[INC.APPLIED_LAYOUT] = want
        notes.append(f"[project] {INC.APPLIED_LAYOUT} = {want!r}")
    # gh-2941: each derived-number enum's order, as this apply rendered it.
    # It refused a renumbering not asked for, so what it records is what
    # it rendered on purpose.
    notes += _write_enum_record(root / FILENAME, cfg, renumbered_on_purpose)
    _owners, module_owners, _ = _provenance(root)
    for mod in modules(cfg):
        table = cfg.setdefault("module", {}).setdefault(mod, {})
        nested = now == "nested"
        had = table.get(INC.APPLIED_OBJECTS, ())
        members = [
            o
            for o in module_objects(cfg, mod)
            if o in had or not is_no_generate_module(cfg, mod)
        ]
        wants = (
            (
                INC.APPLIED_PACKAGE,
                table.get("package", module_paths(mod).pypath)
                if nested
                else None,
            ),
            (
                INC.APPLIED_OBJECTS,
                sorted(members) if nested else None,
            ),
            (APPLIED_REEXPORTS, sorted(module_reexports(cfg, mod)) or None),
        )
        quoted = _re.escape(mod) if "." not in mod else None
        header = (
            rf"module\.(?:{quoted}|\"{_re.escape(mod)}\"|'{_re.escape(mod)}')"
            if quoted
            else rf"module\.(?:\"{_re.escape(mod)}\"|'{_re.escape(mod)}')"
        )
        for key, want in wants:
            if table.get(key) == want:
                continue
            _set_table_key(
                module_owners.get(mod, root / FILENAME),
                header,
                key,
                want,
                spelled=f"module.{_toml_key(mod)}",
                after={
                    INC.APPLIED_OBJECTS: INC.APPLIED_PACKAGE,
                    APPLIED_REEXPORTS: INC.APPLIED_OBJECTS,
                }.get(key),
            )
            if want is None:
                table.pop(key, None)
            else:
                table[key] = want
            notes.append(f"[module.{mod}] {key} = {want!r}")
    if notes:
        _textio.wrote_toml()
    return notes


def record_created(
    root: Path, cfg: dict, module: str, member: "str | None" = None
) -> None:
    """Record in *cfg* that a command just created *module*, or *member* in
    it, in an empty place where the nested layout puts it (gh-2459).

    The command checked the directory was empty and wrote jm's render into
    it, so it is placed: `apply` must not take its sacred core for someone
    else's (`_incpath.placed`). Only under ``nested`` -- where a member's
    directory is its module's package, not the flat ``native/src/<name>``.
    A command other than `apply` records only what it just created, and
    never a claim about anything else:

    - *member* is appended to a module whose record already carries
      ``applied_objects``; a module without one is left for `apply` to
      show and record, members and all;
    - a module's record is begun only by the `jm module` creating it
      (*member* is ``None`` and it has no members yet): beginning it for a
      module that already holds members would declare each of them never
      placed;
    - ``[project] applied_layout`` is written only when every module then
      carries a complete record -- its package, and every member on its
      ``applied_objects`` -- so the record never says less than the tree.
      Otherwise nothing, and the next full `apply` writes it.

    The caller saves *cfg*; :func:`record_applied` rewrites every key after
    the next full `apply`.
    """
    from . import _incpath as INC

    if INC.layout(cfg) != "nested":
        return
    table = cfg.setdefault("module", {}).setdefault(module, {})
    if member is None:
        if INC.APPLIED_PACKAGE not in table and not table.get("objects"):
            table[INC.APPLIED_PACKAGE] = table.get(
                "package", module_paths(module).pypath
            )
            table[INC.APPLIED_OBJECTS] = []
    elif INC.APPLIED_OBJECTS in table:
        if member not in table[INC.APPLIED_OBJECTS]:
            table[INC.APPLIED_OBJECTS] = sorted(
                [*table[INC.APPLIED_OBJECTS], member]
            )
    project = cfg.setdefault("project", {})
    if INC.APPLIED_LAYOUT in project:
        return
    tables = cfg.get("module", {})
    if all(
        INC.APPLIED_PACKAGE in tables.get(mod, {})
        and set(tables[mod].get("objects", []))
        <= set(tables[mod].get(INC.APPLIED_OBJECTS, ()))
        for mod in modules(cfg)
    ):
        # Through `record_applied`'s own line edit, so the key lands where
        # that writer puts it; the caller's save keeps an existing key's
        # place but appends a new one.
        _set_table_key(
            root / FILENAME, r"project", INC.APPLIED_LAYOUT, INC.layout(cfg)
        )
        project[INC.APPLIED_LAYOUT] = INC.layout(cfg)


def forget_placed(cfg: dict, module: str, member: str) -> None:
    """Drop *member* from *module*'s ``applied_objects`` in *cfg* (gh-2459):
    `jm remove` took it, so a member declared again under that name is a
    new place, checked as one."""
    from . import _incpath as INC

    table = (cfg.get("module") or {}).get(module) or {}
    if member in table.get(INC.APPLIED_OBJECTS, []):
        table[INC.APPLIED_OBJECTS] = [
            o for o in table[INC.APPLIED_OBJECTS] if o != member
        ]


def _toml_key(key: str) -> str:
    """*key* as a TOML key: bare when it can be, quoted otherwise."""
    if _re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return _toml_basic_string(key)


def _write_enum_record(
    path: Path, cfg: dict, accepted: "frozenset[str]" = frozenset()
) -> "list[str]":
    """Bring ``[project.applied_enums]`` in *path* to :func:`enum_record`.

    The record's one writer (gh-2941), called by :func:`record_applied`
    after a full `apply` -- the only caller that passes *accepted* -- and by
    :func:`save` after every write, so a verb leaves the record the next
    `apply` would. Surgical line edits, never the layout-preserving dump:
    a new table the dump adds lands between the previous table and the
    comment above the next one, taking the comment from its table
    (gh-1701). Updates *cfg* in place; returns one note when it wrote.
    """
    project = cfg.setdefault("project", {})
    now = enum_record(cfg, accepted)
    had = dict(project.get(APPLIED_ENUMS) or {})
    if now == had:
        return []
    header = rf"project\.{APPLIED_ENUMS}"
    for name in sorted(set(had) - set(now)):
        _set_table_key(path, header, name, None)
    for name, values in now.items():
        if had.get(name) != values:
            _set_table_key(
                path, header, name, values, spelled=f"project.{APPLIED_ENUMS}"
            )
    if now:
        project[APPLIED_ENUMS] = now
    else:
        _drop_empty_table(path, header)
        project.pop(APPLIED_ENUMS, None)
    return [f"[project] {APPLIED_ENUMS} = {now!r}"]


def _drop_empty_table(path: Path, header: str) -> None:
    """Remove the table *header* (a regex) from *path* when it holds no key."""
    text = path.read_text(encoding="utf-8")
    m = _re.search(rf"^\[{header}\][ \t]*\n((?:[ \t]*\n)*)", text, _re.M)
    if m and not _re.match(r"[ \t]*[^\s\[]", text[m.end() :]):
        _textio.write_text(path, text[: m.start()] + text[m.end() :])


def _set_table_key(
    path: Path,
    header: str,
    key: str,
    value: "str | list[str] | None",
    spelled: "str | None" = None,
    after: "str | None" = None,
) -> None:
    """Set ``key = value`` in the table whose header matches the regex
    *header* in the TOML file *path* -- replacing the key's line, adding it
    under the header, or (*value* None) removing it. A table the file does
    not spell is appended as ``[<spelled>]``."""
    text = path.read_text(encoding="utf-8")
    head = _re.search(rf"^\[{header}\][ \t]*(?:#[^\n]*)?\n", text, _re.M)
    if head is None:
        if value is None:
            return
        text = text.rstrip("\n") + f"\n\n[{spelled}]\n"
        head = _re.search(rf"^\[{_re.escape(spelled)}\]\n", text, _re.M)
    end = _re.search(r"^\[", text[head.end() :], _re.M)
    stop = head.end() + (end.start() if end else len(text) - head.end())
    body = text[head.end() : stop]
    line = _re.compile(rf"^[ \t]*{_re.escape(key)}[ \t]*=[^\n]*\n", _re.M)
    literal = (
        "[" + ", ".join(_toml_basic_string(v) for v in value) + "]"
        if isinstance(value, list)
        else None
        if value is None
        else _toml_basic_string(value)
    )
    anchor = (
        _re.compile(rf"^[ \t]*{_re.escape(after)}[ \t]*=[^\n]*\n", _re.M)
        if after
        else None
    )
    if value is None:
        body = line.sub("", body, count=1)
    elif line.search(body):
        body = line.sub(lambda _m: f"{key} = {literal}\n", body, count=1)
    elif anchor is not None and (m := anchor.search(body)):
        body = body[: m.end()] + f"{key} = {literal}\n" + body[m.end() :]
    else:
        body = f"{key} = {literal}\n" + body
    _textio.write_text(path, text[: head.end()] + body + text[stop:])


def stamp_jm_version(root: Path, cfg: dict) -> str | None:
    """Record the running jm version in `[project].jm_version`, monotonically.

    Surgically rewrites only the `jm_version` line in the main manifest (no
    fragment re-dump / churn). Never downgrades the record — a stale CLI keeps
    warning (gh-183) instead of masking itself. Returns the version written, or
    None if nothing changed. Updates `cfg` in place too.
    """
    running = jm_cli_version()
    if running == "unknown":
        return None
    recorded = jm_version(cfg)
    if recorded == running:
        return None
    if recorded and version_tuple(running) < version_tuple(recorded):
        return None  # don't let an older CLI downgrade the record
    mp = root / FILENAME
    try:
        text = mp.read_text(encoding="utf-8")
    except OSError:
        return None
    # A version string holds nothing to escape; it is quoted by the one
    # escaper anyway, so no TOML text jm writes is quoted by hand (gh-1886).
    value = _toml_basic_string(running)
    if _re.search(r"^[ \t]*jm_version[ \t]*=", text, _re.M):
        text = _re.sub(
            r"^([ \t]*jm_version[ \t]*=[ \t]*).*$",
            lambda m: m.group(1) + value,
            text,
            count=1,
            flags=_re.M,
        )
    elif _re.search(r"^\[project\]", text, _re.M):
        text = _re.sub(
            r"^(\[project\][^\n]*\n)",
            lambda m: m.group(1) + f"jm_version = {value}\n",
            text,
            count=1,
            flags=_re.M,
        )
    else:
        return None
    _textio.write_text(mp, text)
    cfg.setdefault("project", {})["jm_version"] = running
    return running


def version_tuple(s: str) -> tuple:
    """Parse 'X.Y.Z…' into a comparable int tuple (non-numeric tail dropped).

    Pre-release suffixes (``0.16.0rc1``) compare by their numeric prefix, so
    ``0.16.0rc1`` and ``0.16.0`` tuple-compare equal — good enough for a skew
    warning (we don't need to order pre-releases).
    """
    out = []
    for part in s.split("."):
        digits = ""
        for ch in part:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        out.append(int(digits))
    return tuple(out)


def project_name(cfg: dict) -> str:
    return cfg.get("project", {}).get("name", "")


def project_version(cfg: dict) -> str:
    """The project version every generated copy is rendered from.

    Reads the manifest only. When ``[project] version`` is omitted, `load`
    has already resolved it from ``pyproject.toml`` (gh-1283), so this sees
    a value either way and needs no root of its own — which is exactly why
    the resolution lives in `load` and not here.

    ``0.1.0`` remains the answer when the manifest omits the key and
    `pyproject.toml` supplies nothing either.
    """
    return cfg.get("project", {}).get("version", "0.1.0")


#: The release segment of a PEP 440 version: the leading run of dotted
#: integers. A pre-release, dev, post or local suffix hangs off the end of it.
_RELEASE_RE = _re.compile(r"[0-9]+(?:\.[0-9]+)*")


def cmake_version(version: str) -> str:
    """The spelling of *version* that CMake's ``project(VERSION)`` accepts.

    CMake takes ``major[.minor[.patch[.tweak]]]`` integers and rejects
    anything else at configure time, so a PEP 440 pre-release such as
    ``1.1.2a47`` has no CMake spelling of its own (gh-1141 found it; gh-2084
    decided it). The CMake copy carries the **release segment** instead,
    ``1.1.2``: the build then configures, and the pre-release is still the
    PyPI and manifest version. Each slot's copy is compared and written in
    this spelling, and the template renders it, so the three cannot disagree.

    A version with no CMake spelling at all is returned unchanged, so the
    copy it would be written into is reported as unwritable rather than
    silently given a different version. That is an epoch (``1!2.0``) or more
    than four integer components.

    Examples
    --------
    >>> cmake_version("1.1.2a47")
    '1.1.2'
    >>> cmake_version("0.2.0")
    '0.2.0'
    >>> cmake_version("1!2.0")
    '1!2.0'
    >>> cmake_version("1.2.3.4.5")
    '1.2.3.4.5'
    """
    m = _RELEASE_RE.match(version)
    if m is None or version[m.end() : m.end() + 1] == "!":
        return version
    release = m.group(0)
    if release.count(".") > 3:
        return version
    return release


def build_system(cfg: dict) -> str:
    """Return 'cmake' (default) or 'make'."""
    return cfg.get("project", {}).get("build", "cmake")


_DEFAULT_PLATFORMS = ["linux", "macos"]


def project_platforms(cfg: dict) -> list[str]:
    """Target platforms declared under ``[project] platforms``.

    Defaults to ``["linux", "macos"]`` when unset. RETIRED as a switch
    (gh-1368): it used to be how a project "targeted Windows", which meant
    emitting MinGW runtime-DLL CMake -- dead code under clang-cl, the Windows
    compiler jm supports, which needs no flag at all. The key is still read
    so an existing manifest keeps loading; see `warn_retired_platforms`.
    """
    v = cfg.get("project", {}).get("platforms")
    if not isinstance(v, (list, tuple)) or not v:
        return list(_DEFAULT_PLATFORMS)
    return [str(p) for p in v]


#: The one notice for a retired `windows` entry, so `load` and `jm new
#: --windows` say the same thing.
WINDOWS_PLATFORM_RETIRED = (
    '[project] platforms = [..., "windows"] no longer does anything: a'
    " generated project builds on Windows with clang-cl as it is, and the"
    " MinGW boilerplate that entry used to emit is gone (gh-1368). Remove"
    " the entry; `jm apply` drops the old blocks from each CMakeLists.txt."
)


def warn_unread_test_libs(cfg: dict) -> "list[str]":
    """Warn, once per process, for each ``test_only`` row that links nothing,
    and return the messages emitted (gh-2983).

    A plain module's ``extra_link_libs`` reach its own C test and benchmark,
    which its functions give it, or its collocated object's. With neither it
    has no such target, so a ``test_only`` row -- which by definition reaches
    nothing else -- has no effect. Advisory: the project builds either way.
    A ``kind`` module's rows are refused (`_keys.row_errors`), and a
    ``no_generate`` module's build files are the author's.
    """
    from . import _report

    said = []
    for module in modules(cfg):
        if (
            module_kind(cfg, module)
            or is_no_generate_module(cfg, module)
            or module_functions(cfg, module)
            or collocated_object(cfg, module)
        ):
            continue
        libs = test_only_libs(module_link_entries(cfg, module))
        if not libs:
            continue
        text = (
            f"[module.{module}] extra_link_libs: test_only "
            f"{', '.join(repr(n) for n in libs)} reaches no target -- the "
            "module has no functions and no object of its own name, so it has "
            "no C test. Declare it on the object whose test calls it "
            "(gh-2983)."
        )
        if _report.warn(text, gates=False, once=True):
            said.append(text)
    return said


def warn_retired_platforms(cfg: dict) -> bool:
    """Say so, once per process, when a manifest still lists ``windows``.
    Advisory: the project builds either way, so nothing here should fail a
    gate. Once, because every command loads the manifest several times --
    the same reason `_keys.warn_unknown_keys` deduplicates."""
    if "windows" not in (p.lower() for p in project_platforms(cfg)):
        return False
    from . import _report

    return _report.warn(WINDOWS_PLATFORM_RETIRED, gates=False, once=True)


_DEFAULT_BENCH_BLOCK_SIZES = [1024, 65536]


def project_bench_block_sizes(cfg: dict) -> list[int]:
    """Block sizes for the generated Python benchmarks (``[project.bench]
    block_sizes``).

    Defaults to ``[1024, 65536]`` — the historical ``_1k`` + ``_64k`` suites
    — when unset, so existing scaffolds are byte-identical. A project that
    only benches large blocks declares e.g.::

        [project.bench]
        block_sizes = [65536]

    and ``jm`` stops reintroducing the ``_1k`` suite on every scaffold /
    reconcile. Sizes are de-duplicated, sorted ascending, and any
    non-positive entry is dropped; an empty / malformed value falls back to
    the default. Only the Python ``bench_<obj>.py`` files honour this — the
    C ``bench_<obj>_core.c`` uses a single fixed block and is unaffected.
    """
    v = cfg.get("project", {}).get("bench", {}).get("block_sizes")
    if not isinstance(v, (list, tuple)) or not v:
        return list(_DEFAULT_BENCH_BLOCK_SIZES)
    sizes = sorted({int(n) for n in v if int(n) > 0})
    return sizes or list(_DEFAULT_BENCH_BLOCK_SIZES)


#: How long `jm bench` lets ONE benchmark run take before it gives up on it.
#: Sized long ago on a desktop x86 core; a Cortex-A53-class board runs the
#: same binary 10-20x slower, which is why it is a key and not a constant
#: (gh-1687).
DEFAULT_BENCH_TIMEOUT = 600.0


def bench_timeout(cfg: dict, override: "float | None" = None) -> float | None:
    """Seconds one benchmark run may take, or ``None`` for no limit.

    The one place the budget is decided, so the C binaries and the pytest
    run cannot come to disagree about it. Read from::

        [project.bench]
        timeout = 3600   # seconds; 0 = no limit

    and overridden for a single run by ``jm bench --timeout S`` (*override*,
    already a number). ``0`` means no limit, on either side. Unset keeps the
    historical 600 s, so no existing project changes behaviour.

    It bounds each benchmark RUN -- one ``bench_<comp>_core`` binary, and
    the one ``pytest --benchmark-only`` invocation -- and nothing else. The
    builds `jm bench` drives are not timed at all: a cold build on the same
    board took 603 s, and a build that is slow is not a failure. That is
    the `jm-run-tests` precedent: a CI job bounds its own wall clock.

    Raises
    ------
    Refusal
        When the value is not a number, or is negative -- refused rather
        than read as "no limit", because a typo would otherwise switch the
        budget off silently.

    Examples
    --------
    >>> bench_timeout({})
    600.0
    >>> bench_timeout({"project": {"bench": {"timeout": 0}}}) is None
    True
    >>> bench_timeout({"project": {"bench": {"timeout": 3600}}})
    3600.0
    >>> bench_timeout({"project": {"bench": {"timeout": 3600}}}, 5.0)
    5.0
    """
    if override is not None:
        raw: object = override
        where = "--timeout"
    else:
        raw = cfg.get("project", {}).get("bench", {}).get("timeout")
        where = "[project.bench] timeout"
        if raw is None:
            return DEFAULT_BENCH_TIMEOUT
    why = f"{where} must be a number of seconds (0 = no limit), not {raw!r}"
    # A TOML `true` would otherwise read as 1 s: bool is an int subclass.
    if isinstance(raw, bool):
        raise Refusal(why)
    try:
        seconds = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise Refusal(why) from None
    # `not >= 0` also refuses NaN, which compares false to everything.
    if not seconds >= 0:
        raise Refusal(why)
    return seconds or None


def c_style(cfg: dict) -> str:
    """C-output style declared under ``[project] c_style`` (gh-265).

    **Legacy alias — ask :func:`c_formatting_on` instead.** Kept so an
    existing manifest keeps working, and still meaningful on its own: it is
    how a project says "format, with whatever ``clang-format`` is on PATH"
    without naming a command.
    """
    return str(cfg.get("project", {}).get("c_style", ""))


def c_formatting_on(cfg: dict) -> bool:
    """Whether jm formats the C it generates (gh-773).

    The single question every caller should ask. It used to be spelled
    ``c_style(cfg) == "clang-format"`` in five places, which is one
    reimplementation short of the rule against peer copies — and the reason
    the two keys drifted apart in meaning.

    **Declaring the command is the opt-in.** That is how the Python side has
    always worked (``_pyfmt``: "no-op unless ``py_format_command`` is
    declared"), and there is no ``py_style`` beside it because there is
    nothing for one to say. ``c_style`` has exactly one legal value, so it
    carried no information ``c_format_command`` does not — and the split's
    only product was a state where you set the command correctly and got
    **nothing**, with no warning, because the existing check only fires the
    other way round (doppler#616).

    So either key turns formatting on:

    - ``c_format_command = [...]`` — the modern spelling; names the binary,
      which is what makes the output reproducible across machines (gh-745).
    - ``c_style = "clang-format"`` — the original; means "use PATH's
      ``clang-format``", i.e. :data:`DEFAULT_C_FORMAT_COMMAND`.

    The behaviour change is confined to the combination that was broken:
    command declared, ``c_style`` unset now formats instead of silently doing
    nothing. A project in that state asked for formatting and was not getting
    it, and ``jm status`` shows the resulting diff on the next run.
    """
    if cfg.get("project", {}).get("c_format_command") is not None:
        return True
    return c_style(cfg) == "clang-format"


# The formatter invocation when none is declared. A bare name, resolved on
# PATH — which is what jm did unconditionally before gh-745.
DEFAULT_C_FORMAT_COMMAND = ["clang-format"]


def c_format_command(cfg: dict) -> list[str]:
    """The ``clang-format`` invocation, as an argv list (gh-745).

    ``c_style`` decides *whether* to format; this decides **which binary
    does it**, and that is the difference between a reproducible project and
    one whose committed bytes depend on the machine. jm used to resolve the
    formatter with a bare ``shutil.which("clang-format")``, so doppler got
    21.1.8 locally and 22.1.8 in CI — same input, different output, and
    ``jm status --check`` flips red across machines the moment ``c_style`` is
    on. A project that pins its formatter (via ``uv.lock``, a pre-commit
    mirror, or an absolute path) had no way to say so::

        [project]
        c_style = "clang-format"
        c_format_command = ["uvx", "clang-format==22.1.8"]

    The command must resolve the **same binary from any working directory**
    (gh-758) — jm formats its temp scaffold from outside the project, so
    ``["uv", "run", "--group", "dev", ...]``, which no-ops outside a project
    and falls back to ``PATH``, formats the two compared sides with two
    different formatters. ``jm status`` reports it when it happens.

    jm appends ``-i --style=file --fallback-style=LLVM`` and the file list, so
    the committed ``.clang-format`` still decides the layout — this changes
    only which executable reads it.

    An **argv list, never a shell string**: splitting a string would have to
    guess about quoting, and the first thing anyone puts here is a path that
    may contain spaces.

    Returns
    -------
    list of str
        The declared command, or ``["clang-format"]`` when unset — which
        reproduces jm's pre-gh-745 behaviour exactly.

    Raises
    ------
    ValueError
        If the value is not a non-empty list of strings. Failing loudly
        matters more than usual here: a silently-ignored formatter command
        looks identical to a working one until two machines disagree, which
        is the very failure this key exists to remove.
    """
    raw = cfg.get("project", {}).get("c_format_command")
    if raw is None:
        return list(DEFAULT_C_FORMAT_COMMAND)
    if isinstance(raw, str):
        raise ValueError(
            "[project] c_format_command must be a list of arguments, not a "
            f'string — write ["uv", "run", "clang-format"], not "{raw}". '
            "A string would have to be split, and jm will not guess where."
        )
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError(
            "[project] c_format_command must be a non-empty list of "
            f"arguments; got {raw!r}."
        )
    if not all(isinstance(a, str) for a in raw):
        raise ValueError(
            "[project] c_format_command must contain only strings; got "
            f"{raw!r}."
        )
    return [str(a) for a in raw]


def py_format_command(cfg: dict) -> list[str]:
    """The generated-Python formatter invocation, or ``[]`` when unset (gh-746).

    The Python twin of :func:`c_format_command`, with one deliberate shape
    difference: there is no separate ``py_style`` on/off key. jm has no
    house-style opinion to toggle for Python — it emits its own layout and
    the project either wants its own formatter run over the result or does
    not — so *declaring the command is the opt-in*::

        [project]
        py_format_command = ["uv", "run", "--group", "dev", "ruff", "format"]

    Routing through the project's own pinned invocation is the whole point,
    exactly as in gh-745: a bare ``ruff`` resolves to whatever is on PATH,
    and two ruff versions format the same input differently.

    Unset returns ``[]`` and nothing runs, so an existing project's output is
    byte-identical to before.

    Raises
    ------
    ValueError
        If the value is not a non-empty list of strings — the same contract
        as ``c_format_command``, for the same reason: a silently-ignored
        formatter command is indistinguishable from a working one until two
        machines disagree.
    """
    raw = cfg.get("project", {}).get("py_format_command")
    if raw is None:
        return []
    if isinstance(raw, str):
        raise ValueError(
            "[project] py_format_command must be a list of arguments, not a "
            f'string — write ["uv", "run", "ruff", "format"], not "{raw}". '
            "A string would have to be split, and jm will not guess where."
        )
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError(
            "[project] py_format_command must be a non-empty list of "
            f"arguments; got {raw!r}."
        )
    if not all(isinstance(a, str) for a in raw):
        raise ValueError(
            "[project] py_format_command must contain only strings; got "
            f"{raw!r}."
        )
    return [str(a) for a in raw]


def is_perf(cfg: dict) -> bool:
    return _truthy(cfg.get("project", {}).get("perf"))


def is_pytest(cfg: dict) -> bool:
    return _truthy(cfg.get("project", {}).get("pytest"))


def is_pytest_benchmark(cfg: dict) -> bool:
    return _truthy(cfg.get("project", {}).get("pytest_benchmark"))


def from_new(
    name: str,
    version: str = "0.1.0",
    build_system: str = "cmake",
    perf: bool = False,
    pytest_: bool = False,
    pytest_benchmark_: bool = False,
    schema: int | None = None,
) -> dict:
    return {
        "project": {
            "name": name,
            "version": version,
            "build": build_system,
            "perf": "true" if perf else "false",
            "pytest": "true" if pytest_ else "false",
            "pytest_benchmark": "true" if pytest_benchmark_ else "false",
            "schema": str(CURRENT_SCHEMA if schema is None else schema),
            "jm_version": jm_cli_version(),
        }
    }


def apps(cfg: dict) -> "list[dict]":
    """The project's apps: its ``[[app]]`` rows, in manifest order (gh-2074).

    Each row is one app -- a C executable, a console script or a PEP 723
    script -- keyed by its ``name``, which is unique within the manifest;
    its target, flags and commands live inside the row. `jm app` appends one
    (:func:`add_app`), `jm remove app` drops one (:func:`drop_app`), and
    `apply` re-renders each.

    The one reader, of one spelling. A single ``[app]`` TABLE is how schema
    8 and earlier spelled the one app a manifest could hold; it is refused
    here, naming `jm upgrade`, whose migration rewrites it as a one-row
    ``[[app]]`` (`_upgrade.AppRows`). Two rows sharing a name are refused
    too: `jm remove app <name>` could not say which one it meant.

    Returns the list the manifest holds -- empty when it declares no app.

    Examples
    --------
    >>> apps({"app": [{"target": "c", "name": "t", "object": "o"}]})
    [{'target': 'c', 'name': 't', 'object': 'o'}]
    >>> apps({})
    []
    """
    rows = cfg.get("app", [])
    if isinstance(rows, dict):
        raise Refusal(
            f"{FILENAME} declares [app] as one table, the spelling of schema"
            " 8 and earlier; this jm reads one [[app]] row per app (gh-2074)."
            " Run `jm upgrade`, which rewrites it as [[app]]."
        )
    seen: "set[str]" = set()
    for row in rows:
        name = row.get("name") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name:
            raise Refusal(
                f"{FILENAME}: an [[app]] row has no `name` ({row!r}); each"
                " app is keyed by its name."
            )
        if name in seen:
            raise Refusal(
                f"{FILENAME}: two [[app]] rows are named {name!r}, and an"
                " app's name is unique within the manifest. Rename or delete"
                " one."
            )
        seen.add(name)
    return rows


def app_entry(
    target: str,
    name: str,
    *,
    object_: "str | None" = None,
    function: "str | None" = None,
    module: "str | None" = None,
    flags: "list[dict] | tuple" = (),
    commands: "list[dict] | tuple" = (),
) -> dict:
    """One ``[[app]]`` row, as `jm app` declares it (gh-2074).

    The source is a module function (with the module that holds it, ``""``
    when unresolved), an object (with its owning module when one was given,
    gh-187), or neither, for a subcommand app. *flags* and *commands* are
    keyed by name: a later one of the same name replaces the earlier, and
    keeps the later one's place. Empty values are not written.

    Examples
    --------
    >>> app_entry("c", "t", object_="o", flags=[
    ...     {"name": "g", "type": "double", "default": "", "help": ""}
    ... ])["flags"]
    [{'name': 'g', 'type': 'double'}]
    >>> app_entry("pep723", "f", function="f", module="m")
    {'target': 'pep723', 'name': 'f', 'function': 'f', 'module': 'm'}
    """
    entry: dict = {"target": target, "name": name}
    if function is not None:
        entry["function"] = function
        entry["module"] = module or ""
    elif object_ is not None:
        entry["object"] = object_
        if module:
            entry["module"] = module  # owning module (gh-187 console scoping)
    rows: "dict[str, dict]" = {}
    for f in flags:
        rows.pop(f["name"], None)
        rows[f["name"]] = {
            k: f[k]
            for k in ("name", "type", "default", "help")
            if f.get(k) not in (None, "")
        }
    if rows:
        entry["flags"] = list(rows.values())
    cmds: "dict[str, dict]" = {}
    for c in commands:
        row = {"name": c["name"]}
        if c.get("help"):
            row["help"] = c["help"]
        if c.get("flags"):
            row["flags"] = [dict(f) for f in c["flags"]]
        cmds.pop(c["name"], None)
        cmds[c["name"]] = row
    if cmds:
        entry["commands"] = list(cmds.values())
    return entry


def add_app(cfg: dict, entry: dict) -> None:
    """Append *entry* to the manifest's ``[[app]]`` rows (gh-2074).

    Appends, never replaces: a second `jm app` beside a first is a second
    app. The caller refuses a name already taken, which :func:`apps` would
    otherwise refuse on the next load.
    """
    apps(cfg)
    cfg.setdefault("app", []).append(entry)


def drop_app(cfg: dict, name: str) -> dict:
    """Remove the ``[[app]]`` row named *name* and return it (gh-2074).

    The key goes with the last row, so a manifest whose apps are all removed
    is the one that never declared any.
    """
    rows = apps(cfg)
    (entry,) = [row for row in rows if row["name"] == name]
    rows.remove(entry)
    if not rows:
        cfg.pop("app", None)
    return entry


def arg_type(cfg: dict, component: str) -> str:
    return cfg.get(component, {}).get("arg_type", "float _Complex")


def return_type(cfg: dict, component: str) -> str:
    """The component's step() return type, defaulted when the key is absent.

    An absent ``return_type`` means what omitting ``--return-type`` means:
    `resolve_return_type`'s default for the component's ``arg_type``. This
    read a constant ``float _Complex`` instead, so a hand-written
    ``arg_type = "double"`` with no ``return_type`` rendered a complex step()
    (gh-1880).

    Examples
    --------
    >>> return_type({"o": {"arg_type": "double"}}, "o")
    'double'
    >>> return_type({"o": {"arg_type": "double[]"}}, "o")
    'void'
    >>> return_type({"o": {"arg_type": "void"}}, "o")
    'float _Complex'
    >>> return_type({"o": {"arg_type": "void", "return_type": "void"}}, "o")
    'void'
    """
    from ._context import resolve_return_type

    return resolve_return_type(
        arg_type(cfg, component),
        cfg.get(component, {}).get("return_type"),
    )


def class_name(cfg: dict, component: str) -> str | None:
    """Return the overridden Python class name, or None to use title-cased component."""
    return cfg.get(component, {}).get("class_name") or None


def resolved_class_name(cfg: dict, component: str) -> str:
    """The Python class *component* renders under: its ``class_name``, else
    :func:`default_class_name` -- the one answer to that question.

    Spelled at seven call sites as ``class_name(cfg, c) or default...(c)``
    until gh-1651, and one that computed only the default -- the standalone
    re-render in ``_glue.component_ctx`` -- made `jm apply` register a
    ``--class-name Renamed`` object as ``Named``: its ``tp_name``, its
    ``PyModule_AddObject`` and its ``.pyi`` class, while ``__init__.py`` still
    imported ``Renamed``. The import failed, and `status` agreed with the
    replay that produced it.

    >>> resolved_class_name({"fir_filter": {}}, "fir_filter")
    'FirFilter'
    >>> resolved_class_name({"named": {"class_name": "Renamed"}}, "named")
    'Renamed'
    """
    return class_name(cfg, component) or default_class_name(component)


def default_class_name(component: str) -> str:
    """Python class name for *component* when no ``class_name`` overrides it.

    The single source of truth for that derivation. Each underscore-separated
    word gets its first letter upper-cased and **the rest left alone**, so an
    id that already carries capitals survives intact.

    That last part is the whole point (gh-628). The C generators used this
    rule while the stub generator used ``str.title()``, which upper-cases the
    first letter and lower-cases every other one — identical for the
    all-lowercase ids jm was designed around, and destructive for anything
    else:

    - ``HalfbandDecimator`` -> ``Halfbanddecimator`` in the stub, while the
      extension defined ``HalfbandDecimator`` and the package re-exported it.
      The stub named a class that did not exist and omitted the one that did.
    - Only an id with a capital after the first character diverged, which is
      why it went unnoticed: ``fir_filter``, ``nco`` and ``acc_f32`` render
      identically under both rules.

    Every caller — the C type name, the ``.pyi`` class, the package
    re-export, ``jm view``'s name-collision check, ``jm remove``'s cleanup —
    must agree on one answer, so they all route here.

    >>> default_class_name("fir_filter")
    'FirFilter'
    >>> default_class_name("acc_f32")
    'AccF32'
    >>> default_class_name("HalfbandDecimator")
    'HalfbandDecimator'
    >>> default_class_name("my_FFT")
    'MyFFT'
    """
    return "".join(w[0].upper() + w[1:] for w in component.split("_") if w)


def object_create_fn(cfg: dict, component: str) -> str | None:
    """Return the object's C constructor override, or None for the default.

    gh-509: a plain object may back its ``tp_init`` with a differently named
    C constructor than ``<component>_create`` (e.g. ``acq_create_continuous``,
    where ``acq_create`` does not exist). ``None`` preserves the historical
    ``<component>_create`` default, byte-identical for every existing project.
    The declared function must take the same argument list the init_params
    already generate — this overrides only the name, not the call shape.
    """
    return cfg.get(component, {}).get("create_fn") or None


def object_create_why(cfg: dict, component: str) -> bool:
    """Whether the object's constructor names its refusal (gh-2552).

    ``create_why = true`` is gh-1706's ``why`` on the constructor: the
    create() the binding calls -- ``create_fn`` or ``<stem>_create`` --
    takes a trailing ``const char **why``, and a refusal raises
    ``create_error`` with the sentence it wrote there, or
    ``create_error_message`` when it wrote none. A view's own constructor is
    a different function, so a view states its own (`view_create_why`).

    >>> object_create_why({"g": {"create_why": True}}, "g")
    True
    >>> object_create_why({"g": {}}, "g")
    False
    """
    return _truthy(cfg.get(component, {}).get("create_why"))


def view_create_why(view: dict) -> bool:
    """Whether a view's constructor names its refusal (gh-2552).

    Never inherited from the parent, unlike ``create_error``: the key states
    the SIGNATURE of the view's own ``create_fn``, a different C function
    from the parent's create().

    >>> view_create_why({"class_name": "B", "create_why": True})
    True
    >>> view_create_why({"class_name": "B"})
    False
    """
    return _truthy(view.get("create_why"))


def object_create_nogil(cfg: dict, component: str) -> bool:
    """Whether the object's constructor runs with the GIL released (gh-3204).

    ``create_nogil = true`` is a method's ``nogil`` on the constructor. It
    is a promise about the C function: it does not touch Python, or takes
    the GIL first. A view's constructor is another function, so a view
    states its own (`view_create_nogil`).

    >>> object_create_nogil({"g": {"create_nogil": True}}, "g")
    True
    >>> object_create_nogil({"g": {}}, "g")
    False
    """
    return _truthy(cfg.get(component, {}).get("create_nogil"))


def view_create_nogil(view: dict) -> bool:
    """Whether a view's constructor runs with the GIL released (gh-3204).

    Never inherited, as `view_create_why` is not: it is a promise about the
    view's own ``create_fn``.

    >>> view_create_nogil({"class_name": "B", "create_nogil": True})
    True
    >>> view_create_nogil({"class_name": "B"})
    False
    """
    return _truthy(view.get("create_nogil"))


def create_errno(
    cfg: dict, component: str, view: "dict | None" = None
) -> dict:
    """A constructor's ``create_errno`` / ``create_filename``, spelled as a
    method's ``error_errno`` / ``error_filename`` (gh-3208).

    One spelling, so the constructor, a method and a teardown are raised by
    one emitter. A view inherits each key as it inherits ``create_error``;
    ``{}`` where the class in force is not ``OSError``, which a view may
    choose over its parent's.

    >>> cfg = {"w": {"create_error": "OSError", "create_errno": True,
    ...              "create_filename": "path"}}
    >>> create_errno(cfg, "w")
    {'error_errno': True, 'error_filename': 'path'}
    >>> create_errno(cfg, "w", {"create_error": "ValueError"})
    {}
    >>> create_errno(cfg, "w", {"create_filename": ""})
    {'error_errno': True}
    """
    table = {**cfg.get(component, {}), **(view or {})}
    if table.get("create_error") != "OSError" or not _truthy(
        table.get("create_errno")
    ):
        return {}
    name = str(table.get("create_filename") or "")
    return {"error_errno": True, **({"error_filename": name} if name else {})}


def view_create_errno(view: dict) -> "bool | None":
    """A view's own ``create_errno``, or ``None`` where it inherits.

    >>> view_create_errno({"create_errno": False}), view_create_errno({})
    (False, None)
    """
    if "create_errno" not in view:
        return None
    return _truthy(view.get("create_errno"))


def _filename_errors(cfg: dict, comp: str) -> "list[str]":
    """Why *comp*'s ``create_errno`` or a filename key cannot be generated.

    gh-3208. A class keeps the path its constructor was given, so what
    ``error_filename`` names is a ``path`` init param of THAT class -- a view
    with its own ``init_params`` has its own -- and one class keeps one.

    Examples
    --------
    >>> row = {"name": "put", "status_return": True, "error": "OSError",
    ...        "error_errno": True, "error_filename": "path"}
    >>> ok = {"w": {"init_params": [{"name": "path", "type": "path"}],
    ...             "methods": [row]}}
    >>> _filename_errors(ok, "w")
    []
    >>> ok["w"]["init_params"] = []
    >>> _filename_errors(ok, "w")[0]
    "[w] 'put' error_filename = 'path' is not a path init param of the \
constructor (it has none)."
    >>> _filename_errors({"w": {"create_errno": True}}, "w")
    ['[w] create_errno needs create_error = "OSError": no other exception \
carries errno.']
    """
    errors: list[str] = []
    for view in [None, *(v for v in views(cfg, comp) if isinstance(v, dict))]:
        table = cfg.get(comp, {}) if view is None else view
        where = (
            f"[{comp}]"
            if view is None
            else f"[[{comp}.views]] {view.get('class_name', '?')!r}"
        )
        category = (
            create_error(cfg, comp)
            if view is None
            else view_create_error(cfg, comp, view)
        )
        if _truthy(table.get("create_errno")) and category != "OSError":
            errors.append(
                f'{where} create_errno needs create_error = "OSError": no '
                "other exception carries errno."
            )
            continue
        both = {**cfg.get(comp, {}), **(view or {})}
        if table.get("create_filename") and not _truthy(
            both.get("create_errno")
        ):
            errors.append(
                f"{where} create_filename needs create_errno = true: an "
                "OSError takes a filename only beside a number."
            )
            continue
        rows = methods(cfg, comp)
        if view is not None:
            own = resolved_view_methods(cfg, comp, view)
            gone = {m.get("name") for m in own} | set(
                view.get("exclude_methods") or []
            )
            rows = [m for m in rows if m.get("name") not in gone] + own
        named = [("create_filename", create_errno(cfg, comp, view))]
        spec = cfg.get(comp, {}).get("destroy")
        named.append(
            ("destroy error_filename", spec if isinstance(spec, dict) else {})
        )
        named += [
            (f"{m.get('name', '?')!r} error_filename", m)
            for m in rows
            # Without `error_errno` the row is refused by itself.
            if isinstance(m, dict) and _truthy(m.get("error_errno"))
        ]
        asked = [
            (label, str(t["error_filename"]))
            for label, t in named
            if t.get("error_filename")
        ]
        if not asked:
            continue
        params = (
            init_params(cfg, comp)
            if view is None
            else view_init_params(cfg, comp, view)
        )
        paths = [p[0] for p in params if p[1] == "path"]
        bad = [(la, n) for la, n in asked if n not in paths]
        for label, name in bad:
            errors.append(
                f"{where} {label} = {name!r} is not a path init param of the "
                f"constructor (it has {', '.join(paths) or 'none'})."
            )
        if not bad and len({n for _, n in asked}) > 1:
            errors.append(
                f"{where} names two paths for its errors: "
                + ", ".join(f"{la} = {n!r}" for la, n in asked)
                + ". An object keeps one."
            )
    return errors


def object_create_name(cfg: dict, component: str) -> str:
    """The C constructor an object's glue calls: THE one answer (gh-1591).

    The declared ``create_fn`` (:func:`object_create_fn`) when there is one,
    else ``<stem>_create`` -- the stem from :mod:`_csym`, the owner of every
    symbol jm derives from a name. Every face that calls or names the
    constructor asks here, so a project that prefixes its symbols cannot
    have one face calling the old name.

    >>> object_create_name({"project": {"name": "p"}, "g": {}}, "g")
    'g_create'
    >>> object_create_name({"project": {"name": "p"},
    ...                     "g": {"create_fn": "g_open"}}, "g")
    'g_open'
    """
    from . import _csym

    return _csym.create_name(
        _csym.stem(cfg, component), object_create_fn(cfg, component)
    )


# ── Destructor declaration ([<comp>.destroy], gh-541 / gh-544) ──────────────
#
# One table rather than five scalars, because the keys only make sense
# together: `error`/`error_message` are meaningless without `returns = "int"`,
# and `aliases` is meaningless without knowing what `name` is. Grouping them
# also keeps the object surface honest — the whole teardown contract is one
# block a reader can take in at once.
#
# Manifest-only, no CLI flag. Five interacting keys is exactly the shape the
# CLI is the wrong tool for (see `_cli_object`'s division of labour: the CLI
# handles simple scalars, TOML handles anything with internal structure).

# The only value of `returns` that changes anything. Anything else is either
# the default (absent / "void") or an authoring error.
DESTROY_RETURNS = frozenset({"", "void", "int"})


def destroy_spec(cfg: dict, component: str) -> dict:
    """Return the component's ``[<comp>.destroy]`` table ({} if undeclared).

    Undeclared means the historical hardcoded behaviour: a Python method
    literally named ``destroy()``, a ``void`` C destructor, and an ``__exit__``
    that can never fail. Every render path collapses to byte-identical output
    in that case, which is what makes the table safe to introduce.

    Parameters
    ----------
    cfg : dict
        Loaded manifest.
    component : str
        Component id, e.g. ``wfm_writer``.

    Returns
    -------
    dict
        The raw table. Keys: ``name``, ``aliases``, ``returns``, ``error``,
        ``error_message``.

    Examples
    --------
    >>> destroy_spec({"w": {"destroy": {"name": "close"}}}, "w")
    {'name': 'close'}
    >>> destroy_spec({"w": {}}, "w")
    {}
    """
    spec = cfg.get(component, {}).get("destroy") or {}
    return dict(spec) if isinstance(spec, dict) else {}


def set_destroy_spec(cfg: dict, component: str, spec: dict) -> dict:
    """Store (or clear, when *spec* is falsy) a component's destroy table."""
    if spec:
        cfg.setdefault(component, {})["destroy"] = dict(spec)
    else:
        cfg.get(component, {}).pop("destroy", None)
    return cfg


def destroy_name(cfg: dict, component: str) -> str:
    """Python method name for teardown (default ``destroy``)."""
    return destroy_spec(cfg, component).get("name") or "destroy"


def destroy_aliases(cfg: dict, component: str) -> list[str]:
    """Additional Python names bound to the same C function ([] if none)."""
    return list(destroy_spec(cfg, component).get("aliases", []))


def destroy_returns_int(cfg: dict, component: str) -> bool:
    """True when the destructor is declared fallible (``returns = "int"``)."""
    return destroy_spec(cfg, component).get("returns") == "int"


def destroy_exit(cfg: dict, component: str) -> str:
    """Declared method ``__exit__`` calls instead of the destructor ("" if none).

    gh-805 §H. jm modelled teardown as ONE operation with possibly several
    Python names — ``destroy_py_names`` returns the names, and every one of
    them binds to the same ``<comp>_destroy``. A C API that separates
    *finalize* from *free* has two operations, and ``__exit__`` wants the
    first: releasing everything that is not memory, while the object stays
    alive and readable.

    Naming a **declared method** rather than a bare C symbol is deliberate.
    The finalizer already exists in the manifest with its own ``fn``,
    ``status_return``, ``error`` and ``error_message``; pointing at it reuses
    all four, so the two faces cannot disagree about whether a failed
    finalize raises. A second C-symbol slot would have re-created exactly the
    gh-541 split this key exists to close.

    Examples
    --------
    >>> destroy_exit({"cap": {"destroy": {"exit": "close"}}}, "cap")
    'close'
    >>> destroy_exit({"cap": {}}, "cap")
    ''
    """
    return destroy_spec(cfg, component).get("exit") or ""


def add_component(
    cfg: dict,
    component: str,
    vars_: list[tuple[str, str, str]],
    arg_type_: str = "float _Complex",
    return_type_: str | None = None,
    array_args_: list[tuple[str, str]] = (),
    no_state_: bool = False,
    no_step_: bool = False,
    no_reset_: bool = False,
    process_global_: bool = False,
    fragment_: str = "",
    opaque_state_: bool = False,
    header_only_: bool = False,
    core_family_: "CoreFamily | None" = None,
    mutable_: bool = False,
    step_delegates_: bool = False,
    serializable_: bool = False,
    exclusive_: bool = False,
    create_nogil_: bool = False,
    create_errno_: bool = False,
    create_filename_: str = "",
    streamable_: bool = False,
    async_stream_: bool = False,
    stream_block_default_: "int | str | dict | None" = None,
    stream_flag_: "dict | None" = None,
    stream_hooks_: bool = True,
    stream_doc_: str = "",
    init_params_: list[tuple[str, str, str]] = (),
    class_name_: str | None = None,
    depends_on_: list[str] = (),
    opaque_fields_: "list[tuple[str, str]]" = (),
    no_ctor_names_: "frozenset[str]" = frozenset(),
    controllable_names_: "frozenset[str]" = frozenset(),
    state_str_hints_: "dict[str, str] | None" = None,
    state_docs_: "dict[str, str] | None" = None,
    extra_link_libs_: list[str] = (),
    extra_include_dirs_: list[str] = (),
    create_fn_: str | None = None,
    doc_: str = "",
    init_post_parse_: str = "",
    set_state_status_errors_: "list[dict] | None" = None,
) -> dict:
    # gh-1880: the renderer's own default, from its one owner. A copy here
    # lacked the `void -> float _Complex` branch, so a generator's manifest
    # said `void` while its header returned a sample: STALE at once, and
    # `jm apply` re-rendered the binding from the manifest and broke the
    # build. Imported here because `_context` imports this module.
    from ._context import resolve_return_type

    rt = resolve_return_type(arg_type_, return_type_)
    state_entries = [
        {
            "name": n,
            "type": t,
            "default": d,
            **({"no_ctor": True} if n in no_ctor_names_ else {}),
            **({"controllable": True} if n in controllable_names_ else {}),
            # gh-1761: TOML-only, so only a replay (`_apply._object_kwargs`)
            # passes it -- dropped here, the replayed manifest has no hint
            # and every file rendered from it calls the plain converter.
            **(
                {"str_hint": state_str_hints_[n]}
                if n in (state_str_hints_ or {})
                else {}
            ),
            # gh-2401: and the field's `doc` (gh-1493), for the same reason:
            # a module's `.pyi` renders from the replayed manifest, so a doc
            # dropped here never reached a module object's class docstring.
            **({"doc": state_docs_[n]} if n in (state_docs_ or {}) else {}),
        }
        for n, t, d in vars_
    ]
    state_entries += [
        {"name": n, "type": t, "opaque": True} for n, t in opaque_fields_
    ]
    entry: dict = {
        "arg_type": arg_type_,
        "return_type": rt,
        "mutable": "true" if mutable_ else "false",
        "no_state": "true" if no_state_ else "false",
        "no_step": "true" if no_step_ else "false",
        "state": state_entries,
    }
    # Only persisted when set — keeps existing manifests byte-identical so
    # non-streamable objects produce no golden-output churn. gh-542 keeps
    # `no_reset` in this opt-in group (unlike `no_step`, which predates the
    # convention and is always written) for the same reason.
    if no_reset_:
        entry["no_reset"] = "true"
    if process_global_:
        entry["process_global"] = "true"
    # gh-1448: written only when it changes something, like the
    # opt-in group above -- an absent key IS "sacred".
    if fragment_ == FRAGMENT_GENERATED:
        entry["fragment"] = FRAGMENT_GENERATED
    if opaque_state_:
        entry["opaque_state"] = "true"
    if header_only_:
        entry["header_only"] = "true"
    if core_family_ is not None:
        entry["core_macro"] = core_family_.macro
        entry["core_args"] = list(core_family_.args)
        entry["core_header"] = core_family_.header
    if step_delegates_:
        entry["step_delegates_to_steps"] = "true"
    if serializable_:
        entry["serializable"] = "true"
    if exclusive_:
        entry["exclusive"] = "true"
    if set_state_status_errors_:
        # gh-2470: beside the flag it refines; refused at load without it.
        entry[SET_STATE_STATUS_ERRORS] = as_named_tables(
            set_state_status_errors_
        )
    if streamable_:
        entry["streamable"] = "true"
    if async_stream_:
        entry["async_stream"] = "true"
    if stream_block_default_ is not None:
        entry["stream_block_default"] = (
            dict(stream_block_default_)
            if isinstance(stream_block_default_, dict)
            else str(stream_block_default_)
        )
    if stream_flag_:
        entry["stream_flag"] = dict(stream_flag_)
    if not stream_hooks_:
        entry["stream_hooks"] = "false"
    if stream_doc_:
        entry["stream_doc"] = stream_doc_
    if create_nogil_:
        entry["create_nogil"] = True
    if create_errno_:  # gh-3208
        entry["create_errno"] = True
    if create_filename_:
        entry["create_filename"] = create_filename_
    if array_args_:
        entry["array_args"] = [
            {"name": n, "type": dt} for n, dt in array_args_
        ]
    if init_params_:
        entry["init_params"] = [
            init_param_tuple_to_dict(p) for p in init_params_
        ]
    if class_name_:
        entry["class_name"] = class_name_
    # gh-1172: the authored class docstring. Persisted here so `jm apply`'s
    # replay can carry it into the temp manifest -- it is a manifest-only key
    # (no `jm object --doc`), and a key the replay drops is one BOTH `apply`
    # and `status` are blind to, because status's reference is the replay.
    if doc_:
        entry["doc"] = doc_
    # gh-1971: same exposure as `doc` above. `init_post_parse` is a manifest-only
    # key (no `jm object` flag writes it), so the replay's temp manifest only has
    # it if it is persisted here; without it the module render, which reads that
    # temp manifest, silently drops a key the real manifest declares.
    if init_post_parse_:
        entry["init_post_parse"] = init_post_parse_
    if create_fn_:
        entry["create_fn"] = create_fn_
    if depends_on_:
        entry["depends_on"] = list(depends_on_)
    if extra_link_libs_:
        entry["extra_link_libs"] = list(extra_link_libs_)
    if extra_include_dirs_:
        entry["extra_include_dirs"] = list(extra_include_dirs_)
    cfg[component] = entry
    return cfg


#: Anything a TOML *multi-line* basic string still forbids raw. Newline is
#: legal there (that is the point); a lone CR, the other C0 controls and
#: U+007F are not.
_TOML_UNSAFE_IN_MULTILINE = _re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")

#: Characters TOML 1.0.0 gives a short escape for inside a basic string.
#: Tab is deliberately escaped too: it is legal raw, but a literal tab in a
#: generated manifest is invisible to a reader diffing it.
_TOML_SHORT_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def _toml_basic_string(value: object) -> str:
    """*value* as a TOML **basic string**, quotes included.

    Anything that is not a string is written as its ``str()`` -- what the
    ``f'key = "{value}"'`` sites gh-1886 routed through here did, so a
    number a hand-written manifest gave a string key reads back as the same
    string it always has. Only the escaping changed.

    gh-844. The one escaper. There were **four**, hand-rolled to three
    different levels of completeness, and three of them emitted strings
    ``tomllib`` refuses:

    ==========================  =======  ======  =========
    path                        lone CR  U+007F  newline
    ==========================  =======  ======  =========
    ``_toml_inline_string``     ok       reject  ok
    ``_str_assign``             reject   reject  ok
    ``_toml_scalar``            reject   reject  reject
    ==========================  =======  ======  =========

    Escaping is spelled out here rather than delegated to ``json.dumps``,
    which gh-838 used on the strength of "JSON's string grammar is a subset of
    TOML's basic string for every character that needs escaping". That claim
    was **wrong by exactly one codepoint**: TOML also forbids a raw ``U+007F``
    and JSON's control set stops at ``U+001F``. A near-subset of another
    format's rules is not a substitute for the rules — so this states TOML's,
    and `tests/test_gh844_toml_escaping.py` checks every path against every
    class of forbidden character rather than against a remembered list.

    gh-1886: and the one *way* a string is quoted in `_dump`. The serializer
    had 130-odd ``f'key = "{value}"'`` sites beside the five that called
    this, so a `const char *` param default -- documented as a C string
    literal, ``"hi"`` -- made every later `apply` refuse its own manifest.
    `tests/test_gh1886_dump_escapes_every_string.py` refuses that shape in
    the source and round-trips a quote, backslash and newline through every
    string the serializer writes.
    """
    out = []
    for ch in str(value):
        if ch in _TOML_SHORT_ESCAPES:
            out.append(_TOML_SHORT_ESCAPES[ch])
        elif ch < "\u0020" or ch == "\u007f":
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_multiline_string(value: str) -> str:
    r"""*value* as a TOML **multi-line** basic string, delimiters included.

    The heredoc form: the opening delimiter, a newline, the text, a newline,
    the closing delimiter. `_str_assign` uses it for prose that has line
    breaks in it, and `_dump` for the C bodies (``impl``, ``create_impl``,
    ``reset_impl``, ``destroy_impl``, ``init_post_parse``), which keep it
    whatever they hold.

    gh-1886. Those C bodies had their own copy of this, which escaped a run
    of three quotes and nothing else -- so a backslash reached TOML raw, and
    a multi-line basic string reads escapes. ``printf("a\n")`` came back with
    a real newline inside the C string literal, and ``'\0'`` made `_dump`
    refuse its own output. So the backslash is doubled here, once, for
    both callers.

    Newline and tab are written raw, which is the point of the form; every
    other character TOML forbids raw in it (a lone CR, the other C0
    controls, U+007F) is written as its escape, so any value is
    representable.

    Leading and trailing newlines are dropped (gh-192): TOML trims the
    newline after the opening delimiter and keeps the one before the closing
    one, so the value reads back with exactly one trailing newline -- which
    the next save drops again, and repeated saves stay byte-stable.

    Examples
    --------
    >>> body = _toml_multiline_string('puts("a' + chr(92) + 'n");')
    >>> body.splitlines()[1]
    'puts("a\\\\n");'
    >>> tomllib.loads("k = " + body)["k"] == 'puts("a' + chr(92) + 'n");\n'
    True
    """
    out = []
    for ch in value.strip("\n"):
        if ch in "\n\t":
            out.append(ch)
        elif ch in _TOML_SHORT_ESCAPES and ch != '"':
            out.append(_TOML_SHORT_ESCAPES[ch])
        elif ch < " " or ch == "\x7f":
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    # A quote is legal on its own; three in a row would close the string.
    body = "".join(out).replace('"""', '\\"\\"\\"')  # not a docstring: TOML
    return '"""\n' + body + '\n"""'  # not a docstring: a TOML string


def _str_assign(key: str, value: str) -> str:
    """Render ``<key> = ...`` for the TOML dump, escaping as needed.

    Multi-line values use a TOML basic multi-line string; single-line values
    use a basic string with quotes/backslashes escaped. Shared by ``doc`` and
    by the ``message`` key on ``[[<comp>.warnings]]`` (gh-481), whose prose is
    authored by a human and routinely contains quotes.
    """
    # gh-844: the multi-line form is for READABILITY, so it is taken only when
    # the value is representable in it — newlines plus otherwise-safe text. A
    # lone CR or a U+007F inside `"""…"""` is just as illegal as inside a basic
    # string, and this branch used to pass both through raw: `"a\r\nb"` took
    # the multi-line path and survived, `"a\rb"` did not. Falling back to the
    # single-line basic string keeps the pretty form where it is correct and is
    # never wrong where it is not.
    if "\n" in value and not _TOML_UNSAFE_IN_MULTILINE.search(value):
        return f"{key} = {_toml_multiline_string(value)}"
    return f"{key} = {_toml_basic_string(value)}"


# ── The manifest writer (gh-2045) ────────────────────────────────────────────
#
# `_dump` turns a manifest dict into TOML text. It was a hand-written emitter
# per table -- thirty of them, each writing the keys it had been taught -- and
# every one fell a key behind the reader: a param's `doc`, `enum`, `out`,
# `rank`, `elements_per_sample` and `str_hint` (gh-2045), an `array_args`
# row's `dtype` (gh-2036), an object's `records`, `fragment` and
# `*_impl_file`, a method's `status_errors` and `releases`, a plain module's
# `platforms`, an `[[enum]]` row's `enumerators`. The keys it did write it
# often wrote through `str()` in quotes, so `streamable = true` came back
# `"True"`, which reads as false (gh-2046). Each fix -- gh-257, gh-549,
# gh-838, gh-1229, gh-1242, gh-1706, gh-1761 -- taught one emitter one more
# key, and the next key arrived behind it.
#
# Now one emitter writes every table, and it writes every key the table holds
# as the TOML value the key's Python type is. What is left per table is
# LAYOUT -- which keys come first, which arrays of tables are `[[...]]` rows,
# which strings are heredocs -- and it is cosmetic: a key the layout does not
# name is still written, after the ones it does. So a key `_keys` accepts
# tomorrow round-trips the day it is added, with no emitter to teach.
#
# What is deliberately NOT written is `_declared`'s, and named there: a key
# beginning `_`, a None value, and a group's expansion. Everything else must
# read back as it was given, and `_dump` checks that it does (`_unfaithful`)
# and refuses to return a text that means anything else -- so a value TOML
# cannot hold fails at the write instead of vanishing from the file.


def _declared(value: object, path: tuple = ()) -> object:
    """*value* as the manifest declares it: what `_dump` writes, and so what
    reading the text back must give.

    Three things a loaded or edited manifest dict can hold are not part of
    the declaration, and are left out on purpose -- the only keys `_dump`
    does not write:

    - a key beginning ``_`` inside a table: state a command attached at run
      time (``_doc_blocks``, ``_group``, ``_template``,
      ``_version_deferred``), never authored. Not a NAME the author chose:
      a component, a module or a ``reexports`` submodule may be called
      ``_x``, and is written. :func:`is_runtime_key` draws the line, for the
      layout-preserving writer (`_sync`) too (gh-2608);
    - a None value: TOML has no null, and every reader takes None as absent;
    - a row carrying `GROUP_ORIGIN_KEY`: `load` expanded it from an
      ``[[<obj>.init_groups]]`` row, which is what persists (gh-999). A list
      that held nothing else is the expansion entire, and goes with it.

    Tuples come back as lists, which is what TOML reads them as.

    Examples
    --------
    >>> _declared({"o": {"doc": None, "_doc_blocks": [], "mutable": True}})
    {'o': {'mutable': True}}
    >>> _declared({"_x": {"init_params": [{"name": "a", "_group": "g"}]}})
    {'_x': {}}
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if item is None or is_runtime_key(path, key):
                continue
            if isinstance(item, (list, tuple)):
                kept = [
                    row
                    for row in item
                    if not (
                        isinstance(row, dict) and row.get(GROUP_ORIGIN_KEY)
                    )
                ]
                if item and not kept:
                    continue
                item = kept
            out[key] = _declared(item, path + (key,))
        return out
    if isinstance(value, (list, tuple)):
        return [_declared(item, path) for item in value]
    return value


#: A key TOML reads bare. Any other -- a dotted module id, a sub-package name
#: holding a dot, a key with a space or a quote -- is written quoted, or it
#: would mean a nested table or fail to parse (gh-2047).
_BARE_KEY_RE = _re.compile(r"[A-Za-z0-9_-]+")


def _toml_key(key: object) -> str:
    """*key* as a TOML key: bare when TOML allows it, quoted otherwise.

    Examples
    --------
    >>> _toml_key("arg_type"), _toml_key("dsp.filters"), _toml_key("a b")
    ('arg_type', '"dsp.filters"', '"a b"')
    """
    text = str(key)
    return text if _BARE_KEY_RE.fullmatch(text) else _toml_basic_string(text)


def _shape(path: "tuple[str, ...]") -> str:
    """*path* with each name the author chose spelled ``<obj>`` or ``*``.

    The layout is declared per SHAPE, not per path: ``("o", "methods")``
    and ``("filt", "methods")`` are both ``<obj>.methods``. A component is
    ``<obj>``; a module id, a codec and a template are ``*``; and every
    table under ``[project]`` is, because jm names none of them.

    Examples
    --------
    >>> _shape(("o", "methods", "params"))
    '<obj>.methods.params'
    >>> _shape(("module", "dsp.filt", "functions"))
    'module.*.functions'
    >>> _shape(("project", "libraries", "dsp"))
    'project.*.*'
    """
    if not path:
        return ""
    head, rest = path[0], list(path[1:])
    if head == "project":
        rest = ["*"] * len(rest)
    elif head in ("module", "codec", "template") and rest:
        rest[0] = "*"
    elif head not in RESERVED_SECTIONS:
        head = "<obj>"
    return ".".join([head, *rest])


# -- The layout: cosmetic, and only that ------------------------------------
#
# Each entry says how a table has always been laid out, so a manifest that
# round-tripped before this writer is written byte for byte as it was. None of
# it decides WHETHER a key is written: every key is.

_METHOD_ORDER = (
    "name", "doc", "arg_type", "return_type", "varargs", "manual_stub",
    "variable_output", "pass_capacity", "exact_max_out", "count_default",
    "count_name", "out_cols", "nogil", "none_on_empty", "error_on_empty",
    "batch", "multi_output", "extra_args", "params", "out_type",
    "out_divisor", "bench", "max_results", "result_fields", "single",
    "py_return_type", "max_out", "max_out_fn", "max_out_args", "short_out",
)  # fmt: skip
_PROPERTY_ORDER = (
    "name", "doc", "type", "enum", "writable", "field", "buf_field",
    "len_field", "valid_field", "expr", "value_type", "count_fn", "key_fn",
    "value_fn",
)  # fmt: skip
_STATE_ORDER = (
    "name", "type", "default", "opaque", "no_ctor", "controllable",
)  # fmt: skip
_FUNCTION_ORDER = (
    "name", "doc", "return_type", "out_type", "variable_output", "out_size",
    "max_results_param", "result_fields", "params", "inline",
)  # fmt: skip
#: A module's values after the ones its kind names, and its tables -- in the
#: one order every kind has written them.
_MODULE_TAIL = (
    "doc", "extra_types", "module_init_fn", "extra_link_libs",
    "extra_include_dirs",
    "reexports",
    "functions", "init_params", "create_args", "create_post", "methods",
    "properties", "getters", "source", "segment", "timeline", "oo",
    "composer", "json", "serializers", "settings",
)  # fmt: skip
_KIND_MODULE_HEAD = (
    "applied_package", "applied_objects", "applied_reexports",
    "no_generate", "kind", "backing", "capsule_name", "package", "header",
)  # fmt: skip
#: ``[module.X]`` by kind; the rest of the kind's vocabulary follows sorted,
#: as gh-1229 wrote it. A plain module has no vocabulary in `_keys`.
_MODULE_ORDER: "dict[str, tuple[str, ...]]" = {
    # gh-2459: `applied_package` / `applied_objects` are jm's record,
    # written first by `record_applied`, so a later save leaves them be.
    "": ("applied_package", "applied_objects", "applied_reexports",
         "no_generate",
         "functions_in_core", "objects", "package")
    + _MODULE_TAIL,
    **{
        kind: _KIND_MODULE_HEAD
        + {
            "handle": (
                "type_name", "create_fn", "init_fn", "close_fn",
                "handle_type", "optional_backend", "serializable",
                "set_state_status_errors",
                "context_manager",
            ),
            "composer": ("composes", "sample_type"),
        }.get(kind, ())
        + ("depends_on",)
        + _MODULE_TAIL
        for kind in _MODULE_KEYS_BY_KIND
    },
}  # fmt: skip
_OBJECT_ORDER = (
    "module", "arg_type", "return_type", "mutable", "no_state", "no_step",
    "no_reset", "opaque_state", "process_global", "no_python_bench",
    "header_only",
    "core_macro", "core_header", "step_delegates_to_steps", "serializable",
    "set_state_status_errors", "exclusive",
    "streamable", "async_stream", "stream_block_default", "stream_flag",
    "stream_hooks", "stream_doc", "class_name",
    "create_fn", "create_error", "create_error_message", "create_why",
    "create_nogil", "create_errno", "create_filename",
    "doc", "depends_on", "extra_link_libs", "extra_include_dirs", "core_args",
    "impl", "create_impl", "reset_impl", "destroy_impl", "init_post_parse",
    "destroy", "array_args", "state", "init_params", "init_groups",
    "records", "methods", "properties", "extra_methods", "warnings",
    "views",
)  # fmt: skip
_COMPOSER_FIELD_ORDER = (
    "name", "type", "enum", "default", "bytes", "complex", "c_ptr", "c_len",
    "aliases", "coerce", "coerce_str_fn", "get_fn", "set_fn",
    *_COMPOSER_OWNED_PTR_KEYS, "doc",
)  # fmt: skip
_INIT_PARAM_ORDER = tuple(key for key, _is_bool in _INIT_PARAM_FIELDS)
_FIELD_ORDER = ("name", "type", "doc")


def _then_sorted(order: "tuple[str, ...]", vocab: "frozenset[str]") -> tuple:
    """*order*, then the rest of *vocab* sorted: where the accepted keys no
    hand-written branch named have always gone (gh-1229, gh-1242)."""
    return order + tuple(sorted(vocab - set(order)))


#: Shape -> the keys written first, in this order. The rest follow in the
#: table's own order.
_KEY_ORDER: "dict[str, tuple[str, ...]]" = {
    "enum": ("name", "values"),
    "group": ("name", "fields"),
    "group.fields": _INIT_PARAM_ORDER,
    "app": ("target", "name", "function", "object", "module"),
    "app.flags": ("name", "type", "default", "help"),
    "app.commands": ("name", "help", "flags"),
    "app.commands.flags": ("name", "type", "default", "help"),
    "module.*": _MODULE_ORDER[""],
    **{
        f"module.*[{kind}]": _then_sorted(_MODULE_ORDER[kind], vocab)
        for kind, vocab in _MODULE_KEYS_BY_KIND.items()
    },
    "module.*.depends_on": ("name", "link", "test_only"),
    "module.*.extra_link_libs": ("name", "test_only"),
    "module.*.functions": _then_sorted(_FUNCTION_ORDER, _FUNCTION_KEYS),
    "module.*.functions.params": (
        "name", "type", "out", "default", "capsule", "header",
    ),
    "module.*.functions.result_fields": _FIELD_ORDER,
    "module.*.init_params": ("name", "type", "default"),
    "module.*.create_args": ("name", "type", "enum", "default", "kwonly"),
    "module.*.create_post": ("fn", "when", "arg"),
    "module.*.methods": (
        "name", "fn", "arg_type", "return_type", "returns", "caller_out",
        "nogil", "args",
    ),
    "module.*.properties": ("name", "type", "writable"),
    "module.*.getters": ("fn", "out", "cache", "fields"),
    "module.*.source": (
        "object", "struct", "type_name", "fields", "computed", "ranged",
        "generates",
    ),
    "module.*.source.fields": _COMPOSER_FIELD_ORDER,
    "module.*.source.computed": ("name", "type", "fn", "doc"),
    "module.*.source.ranged": ("name", "flag"),
    "module.*.source.generates": (
        "generator", "bridge_fn", "bridge_error_fn", "state_type",
        "steps_fn", "step_fn", "reset_fn", "destroy_fn", "header",
        "output_type",
    ),
    "module.*.segment": (
        "type_name", "struct", "sources", "sources_member", "count_member",
        "flat_sources", "fields", "ranged",
    ),
    "module.*.segment.fields": _COMPOSER_FIELD_ORDER,
    "module.*.segment.ranged": ("name", "flag"),
    "module.*.timeline": ("type_name", "loop"),
    "module.*.oo": ("factories", "emit", "discriminant", "composer_type_name"),
    "module.*.composer": ("stream", "to_dict", "realtime"),
    "module.*.json": (
        "enabled", "to_json_fn", "from_json_fn", "from_file_fn", "header",
        "include_dir", "from_json_why", "from_file_why", "to_json_trailing",
    ),
    "module.*.serializers": ("name", "fn", "returns", "header", "params"),
    "module.*.serializers.params": _COMPOSER_FIELD_ORDER,
    "module.*.settings": ("name", "setter_fn", "getter_fn", "type", "enum"),
    "<obj>": _OBJECT_ORDER,
    "<obj>.depends_on": ("name", "link", "test_only"),
    "<obj>.extra_link_libs": ("name", "test_only"),
    "<obj>.destroy": (
        "name", "aliases", "returns", "error", "error_message",
        "error_errno", "error_filename", "exit", "wake",
    ),
    "<obj>.array_args": ("name", "type", "dtype"),
    "<obj>.state": _then_sorted(_STATE_ORDER, _STATE_KEYS),
    "<obj>.init_params": _INIT_PARAM_ORDER,
    "<obj>.init_groups": ("group", "prefix"),
    "<obj>.records": ("name", "type", "doc", "fields"),
    "<obj>.records.fields": _FIELD_ORDER,
    "<obj>.extra_methods": ("name", "fn", "flags", "args", "returns", "doc"),
    "<obj>.views": (
        "class_name", "module", "create_fn", "create_core", "doc",
        "init_params",
        "exclude_properties", "exclude_methods", "create_error",
        "create_error_message", "create_why", "create_nogil",
        "create_errno", "create_filename", "warnings", "methods",
        "properties",
    ),
    "<obj>.views.init_params": _INIT_PARAM_ORDER,
}  # fmt: skip

_PARAM_ORDER = ("name", "type", "default", "role", "capsule", "header")
#: An object's members, laid out alike where a view adds or overrides one
#: (gh-504): ``<obj>.methods`` and ``<obj>.views.methods`` are one layout.
_MEMBER_ORDER: "dict[str, tuple[str, ...]]" = {
    "methods": _METHOD_ORDER,
    "methods.params": _PARAM_ORDER,
    "methods.extra_args": _PARAM_ORDER,
    "methods.result_fields": _FIELD_ORDER,
    "properties": _then_sorted(_PROPERTY_ORDER, _PROPERTY_KEYS),
    "warnings": ("after", "condition", "category", "message", "stacklevel"),
}
_KEY_ORDER.update(
    {
        f"{owner}.{member}": order
        for owner in ("<obj>", "<obj>.views")
        for member, order in _MEMBER_ORDER.items()
    }
)

#: Shapes whose table is written under its own ``[a.b]`` header. Any other
#: table below the top level is written inline, ``key = { ... }``.
_TABLE_SHAPES = frozenset(
    {
        "project.*",
        "project.*.*",
        "module.*",
        "module.*.source",
        "module.*.source.generates",
        "module.*.segment",
        "module.*.timeline",
        "module.*.oo",
        "module.*.composer",
        "module.*.json",
        "<obj>.destroy",
        "codec.*",
        "template.*",
    }
)

#: Shapes whose array of tables is written as ``[[a.b]]`` rows. Any other
#: below the top level is written inline, ``key = [{ ... }]``.
_ROW_SHAPES = frozenset(
    {
        "group.fields",
        "app.flags",
        "app.commands",
        "module.*.functions",
        "module.*.init_params",
        "module.*.create_args",
        "module.*.create_post",
        "module.*.methods",
        "module.*.properties",
        "module.*.getters",
        "module.*.serializers",
        "module.*.settings",
        "<obj>.array_args",
        "<obj>.state",
        "<obj>.init_params",
        "<obj>.init_groups",
        "<obj>.records",
        "<obj>.methods",
        "<obj>.properties",
        "<obj>.extra_methods",
        "<obj>.warnings",
        "<obj>.views",
        "<obj>.views.warnings",
        "<obj>.views.methods",
        "<obj>.views.properties",
    }
)

#: Inline tables written ``{a = 1}`` rather than ``{ a = 1 }``: the call
#: shapes, which always have been.
_COMPACT_SHAPES = frozenset(
    {
        "app.commands.flags",
        "module.*.functions.params",
        "module.*.functions.result_fields",
        "<obj>.methods.params",
        "<obj>.methods.extra_args",
        "<obj>.methods.result_fields",
        "<obj>.views.methods.params",
        "<obj>.views.methods.extra_args",
        "<obj>.views.methods.result_fields",
        "<obj>.views.init_params",
    }
)

#: The C bodies, always written as a ``\"\"\"`` heredoc whatever they hold.
_HEREDOC_SHAPES = frozenset(
    {
        "<obj>.impl",
        "<obj>.create_impl",
        "<obj>.reset_impl",
        "<obj>.destroy_impl",
        "<obj>.init_post_parse",
    }
)


def _is_prose(key: str) -> bool:
    """True for a key whose string is prose a human wrote: written in the
    readable multi-line form when it has line breaks (`_str_assign`)."""
    return key in ("doc", "message", "help") or key.endswith(
        ("_doc", "_message")
    )


def _ordered(shape: str, table: dict) -> list:
    """*table*'s keys: the layout's for *shape* first, then the rest as
    the table holds them. A table with a ``kind`` (a module) is laid out
    as that kind, where the layout names one.

    >>> _ordered("<obj>.array_args", {"dtype": "float32", "name": "taps"})
    ['name', 'dtype']
    """
    kind = table.get("kind")
    order = _KEY_ORDER.get(f"{shape}[{kind}]", _KEY_ORDER.get(shape, ()))
    first = [k for k in order if k in table]
    return first + [k for k in table if k not in first]


def _placement(path: "tuple[str, ...]", value: object) -> str:
    """How *value* at *path* is written: ``"table"`` under its own header,
    ``"rows"`` as ``[[...]]`` rows, or ``"value"`` on its key's line.

    A top-level section is always a table or rows -- there is no other way
    to write it -- and below that the layout decides.
    """
    shape = _shape(path)
    if isinstance(value, dict):
        if len(path) == 1 or shape in _TABLE_SHAPES:
            return "table"
    elif _is_rows(value):
        if len(path) == 1 or shape in _ROW_SHAPES:
            return "rows"
    return "value"


def _toml_scalar(v: object) -> str:
    """*v* as a TOML scalar literal, of the type *v* is.

    A bool is a bool and a number a number -- never their ``str()`` in
    quotes, which is how ``streamable = true`` came back ``"True"`` (gh-2046).
    A date or time is TOML's own literal. Anything with no TOML type is
    written as its ``str()``, which `_unfaithful` accepts as what it is.
    """
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (_dt.date, _dt.time)):
        return v.isoformat()
    # gh-844: was `\\` and `"` only — no newline, CR or U+007F — and it is
    # what `_toml_value` falls through to for every generically-rendered
    # section, so it was the widest of the four broken paths.
    return _toml_basic_string(str(v))


def _inline(path: "tuple[str, ...]", v: object) -> str:
    """*v* as a TOML value on one line: a scalar, an array or an inline
    table, keyed and laid out as *path*'s shape says."""
    if isinstance(v, dict):
        shape = _shape(path)
        parts = ", ".join(
            f"{_toml_key(k)} = {_inline(path + (k,), v[k])}"
            for k in _ordered(shape, v)
        )
        if not parts:
            return "{}"
        return (
            "{" + parts + "}" if shape in _COMPACT_SHAPES else f"{{ {parts} }}"
        )
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_inline(path, x) for x in v) + "]"
    return _toml_scalar(v)


def _toml_value(v: object) -> str:
    """*v* as a TOML value — scalar, array, or inline table — of its type.

    Examples
    --------
    >>> _toml_value({"name": "x", "link": True, "n": 2})
    '{ name = "x", link = true, n = 2 }'
    """
    return _inline((), v)


def _assign(path: "tuple[str, ...]", key: str, value: object) -> str:
    """The ``key = value`` line for *key* in the table at *path*."""
    name = _toml_key(key)
    if isinstance(value, str):
        if _shape(path + (key,)) in _HEREDOC_SHAPES:
            return f"{name} = {_toml_multiline_string(value)}"
        if _is_prose(key):
            return _str_assign(name, value)
        return f"{name} = {_toml_basic_string(value)}"
    return f"{name} = {_inline(path + (key,), value)}"


def _root_order(doc: dict) -> list:
    """The top-level sections in the order a manifest has always read:
    ``[project]``, the ``[[enum]]`` and ``[[group]]`` registries the rest
    refer to, the modules, the components, ``[app]``, then any other."""
    first = [k for k in ("project", "enum", "group", "module") if k in doc]
    rest = [k for k in doc if k not in first]
    comps = [k for k in rest if k not in RESERVED_SECTIONS]
    tail = [k for k in rest if k in RESERVED_SECTIONS]
    tail.sort(key=lambda k: k != "app")
    return first + comps + tail


def _emit(lines: "list[str]", path: tuple, table: dict, row: bool) -> None:
    """Append *table*, at *path*, to *lines*: its header, its values, a
    blank line, then each table and row array under it.

    Values precede tables because TOML binds a key to the LAST header above
    it -- a value written after a sub-table belongs to the sub-table. That
    is also why the document's own values come before every section
    (gh-2047). A table holding only tables (``[module]``, ``[codec]``) needs
    no header of its own: theirs define it.
    """
    order = _root_order(table) if not path else _ordered(_shape(path), table)
    values, tables = [], []
    for key in order:
        kind = _placement(path + (key,), table[key])
        (values if kind == "value" else tables).append((key, kind))
    header = bool(path) and (
        row
        or bool(values)
        or not tables
        or any(kind == "rows" for _key, kind in tables)
    )
    if header:
        dotted = ".".join(_toml_key(k) for k in path)
        lines.append(f"[[{dotted}]]" if row else f"[{dotted}]")
    for key, _kind in values:
        lines.append(_assign(path, key, table[key]))
    # A row runs straight into its own rows (`[[o.views]]` into
    # `[[o.views.methods]]`), as a view and a group always have; everything
    # else ends on a blank line.
    if (header or values) and not (row and tables):
        lines.append("")
    for key, kind in tables:
        if kind == "table":
            _emit(lines, path + (key,), table[key], row=False)
        else:
            for item in table[key]:
                _emit(lines, path + (key,), item, row=True)


def _render(doc: dict) -> str:
    """*doc*, already `_declared`, as TOML text."""
    lines: "list[str]" = []
    _emit(lines, (), doc, row=False)
    return "\n".join(lines)


#: The Python types `tomllib` reads a TOML scalar as.
_TOML_SCALARS = (str, bool, int, float, _dt.date, _dt.time)


def _unfaithful(want: object, got: object, path: tuple = ()) -> "tuple | None":
    """The first path at which *got* -- the text read back -- differs from
    *want*, the `_declared` manifest; None when it reads back as given.

    Two differences are the writer's own conventions, and accepted:

    - the ``\"\"\"`` form of a C body, or of prose with line breaks, reads
      back with one trailing newline and no leading one (gh-192), which the
      next write strips again, so repeated writes are byte-stable;
    - a value with no TOML type reads back as its ``str()``.

    Types are compared exactly: ``"True"`` for ``True`` is the gh-2046 bug,
    and ``1`` for ``True`` would be another.
    """
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return path
        for key in want:
            if key not in got:
                return path + (key,)
            bad = _unfaithful(want[key], got[key], path + (key,))
            if bad is not None:
                return bad
        extra = [key for key in got if key not in want]
        return path + (extra[0],) if extra else None
    if isinstance(want, list):
        if not isinstance(got, list) or len(got) != len(want):
            return path
        for i, (w, g) in enumerate(zip(want, got)):
            bad = _unfaithful(w, g, path + (i,))
            if bad is not None:
                return bad
        return None
    if type(want) is type(got):
        if want == got or (want != want and got != got):  # NaN is NaN
            return None
        key = next((k for k in reversed(path) if isinstance(k, str)), "")
        heredoc = _shape(
            tuple(k for k in path if isinstance(k, str))
        ) in _HEREDOC_SHAPES or (_is_prose(key) and "\n" in want)
        if heredoc and got == want.strip("\n") + "\n":
            return None
        return path
    if (
        want is not None
        and not isinstance(want, _TOML_SCALARS)
        and got == str(want)
    ):
        return None
    return path


def _reparse_or_raise(text: str) -> dict:
    """Parse what `_dump` just produced, refusing to hand back bad TOML.

    gh-844. `_dump` has always re-parsed its own output — to find sections it
    failed to render (gh-763) — and on a `TOMLDecodeError` it **returned the
    text anyway**. So a serializer bug became a manifest that broke the *next*
    command, in a different verb from the one that wrote it, which is exactly
    why three separate escaping bugs went unnoticed across three releases.

    There is no false alarm to weigh against raising: if `tomllib` cannot read
    what jm just emitted, the text is wrong by definition. Anything reaching
    here is a jm bug, and failing at the moment of authorship is what makes
    the next one findable.
    """
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            f"just-makeit generated a manifest it cannot read back: {exc}\n"
            "This is a bug in jm's TOML serializer, not in your project. "
            "Nothing has been written."
        ) from exc


def _dotted(path: tuple) -> str:
    """*path* as a reader would name it.

    >>> _dotted(("o", "methods", 0, "params"))
    'o.methods[0].params'
    """
    out = ""
    for key in path:
        out += f"[{key}]" if isinstance(key, int) else f".{key}"
    return out.lstrip(".")


def _at(node: object, path: tuple) -> object:
    """The value at *path* in *node*, or None where it has none."""
    for key in path:
        try:
            node = node[key]  # type: ignore[index]
        except (KeyError, IndexError, TypeError):
            return None
    return node


def _dump(cfg: dict) -> str:
    """*cfg* as manifest TOML: every key it declares, each as its own type.

    gh-2045. The one writer behind every whole-manifest rewrite -- a new
    fragment, `jm split-objects`, `jm migrate-to-fragments`, a replay's
    scratch tree, an install without tomlkit -- so what it drops, every
    one of them drops. It drops only what `_declared` names.

    It reads its text back before returning it, and refuses -- writing
    nothing -- when that text means anything other than *cfg*: unreadable
    TOML (gh-844), or a value that did not survive (gh-763, gh-2045). A
    silent loss here surfaces commands later as a feature that switched
    itself off; a refusal names the value at the write that lost it.

    Examples
    --------
    >>> print(_dump({"o": {"streamable": True, "stream_block_default": 64}}))
    [o]
    streamable = true
    stream_block_default = 64
    <BLANKLINE>
    """
    doc = _declared(cfg)
    text = _render(doc)
    bad = _unfaithful(doc, _reparse_or_raise(text))
    if bad is not None:
        raise ValueError(
            f"jm cannot faithfully serialise `{_dotted(bad)}` "
            f"({_at(doc, bad)!r}) and will not write a manifest that loses "
            "it. Please report this value's shape (gh-2045)."
        )
    return text


def _dump_generic(name: str, value: object) -> str:
    """One top-level key, *name*, rendered as `_dump` renders it."""
    return _render(_declared({name: value}))


#: What an absent ``fragment`` key means -- today's behaviour, so a manifest
#: that never mentions it renders exactly what it renders now (gh-1448).
FRAGMENT_SACRED = "sacred"
FRAGMENT_GENERATED = "generated"
FRAGMENT_KINDS = (FRAGMENT_SACRED, FRAGMENT_GENERATED)


def fragment_kind(cfg: dict, comp: str) -> str:
    """Who owns ``<mod>_ext_<comp>.c``'s content (gh-1448).

    The values are the words the DOCS use with users -- Sacred and Glue --
    rather than `_createonly`'s internal `JM`/`AUTHOR`. The manifest is the
    user's file, and its reader has the docs' model: `fragment = "jm"` makes
    them ask "jm *what*?", while `"generated"` answers itself.

    Deliberately a string, not a boolean. A flag standing in for a question
    is a trap this repo has paid for four times (`allow_none` meaning "is
    this a constructor", `required` meaning "is this a capsule"), and a
    third ownership state is easy to imagine.

    Examples
    --------
    >>> fragment_kind({}, "blk")
    'sacred'
    >>> fragment_kind({"blk": {"fragment": "generated"}}, "blk")
    'generated'
    """
    raw = str((cfg.get(comp) or {}).get("fragment") or "").strip().lower()
    return raw if raw in FRAGMENT_KINDS else FRAGMENT_SACRED


def set_fragment_kind(cfg: dict, comp: str, kind: str) -> dict:
    """Declare who owns *comp*'s module fragment (gh-1448).

    The write `jm adopt` makes, and the only one: the key is the whole
    declaration, and `apply` does the rest.

    >>> set_fragment_kind({"blk": {}}, "blk", "generated")["blk"]
    {'fragment': 'generated'}
    """
    if kind not in FRAGMENT_KINDS:
        raise ValueError(f"fragment kind must be one of {FRAGMENT_KINDS}")
    cfg.setdefault(comp, {})["fragment"] = kind
    return cfg
