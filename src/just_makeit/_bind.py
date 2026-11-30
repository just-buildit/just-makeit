"""
_bind.py — ``just-makeit bind`` command.

Reads ``<comp>_core.h`` and synthesises ``<comp>_ext.c`` (plus the
matching ``.pyi``) without consulting ``just-makeit.toml``.  Designed
as the header-driven path described in
``docs/developers/bind-design.md``: a header the manifest does not
declare. A component it does declare is refused (gh-2072) -- its binding
is ``jm apply``'s, rendered from the manifest.

Supported shapes (Phase 3b)
---------------------------
- State struct with scalar fields and/or opaque pointer fields. A struct,
  union or enum nested in it is not bound, and is named in a warning
  (gh-3007).
- Constructor taking state fields in order; ctor params not matching
  a state field become init_params.
- Inline ``<comp>_step()`` with one scalar arg and scalar return.
- Getter/setter pairs (``<comp>_get_<field>`` /
  ``<comp>_set_<field>``) → Python properties.
- Custom verbs: any other ``<comp>_<verb>(state, ...)`` declaration
  whose return type and (optionally) single scalar arg can be parsed.
- Variable-output methods: ``<comp>_<verb>`` paired with a
  ``<comp>_<verb>_max_out`` sibling declaration.
- Opaque state: forward-declared struct (no ``{ ... }`` body in the
  header); skip field discovery.

When a declaration is found but cannot be parsed (unknown type, complex
multi-param signature), it is skipped with a warning rather than a hard
error — the user can add those methods via TOML.

Package name comes from ``pyproject.toml`` in the project root. The
header layout and the C prefix come from ``just-makeit.toml`` when there is
one, and from the tree when there is not (gh-1895): see :func:`run`.
"""

from __future__ import annotations

from . import _textio

import re
import sys
from pathlib import Path

from . import _config as C
from . import _csym as CSYM
from . import _context as Ctx
from . import _render as R
from . import _stubs as S
from . import _types as T
from . import _incpath as INC
from ._docsync import _body_end, _code_mask, _functions, _structure
from ._docstring import _STRUCT_OPEN_RE, _struct_bodies
from ._context._parse import _build_ml_doc
from ._init import _make_component_ctx
from ._object import _top_level_items


# The state struct's type name, and the component it is the state of.
_STATE_NAME_RE = re.compile(r"(\w+)_state_t\Z")
# A member declared with its own braces: its keyword, what is inside them,
# and the declarators after.
_NESTED_RE = re.compile(
    r"\b(struct|union|enum)\b[^{};]*\{(.*)\}([^{}]*);\Z", re.S
)
# A member's name: the identifier its declaration ends at.
_MEMBER_NAME_RE = re.compile(r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\]\s*)*[;,]")

# One field per line: "<type> <name>;"  (allows multi-word types like
# "float _Complex", "unsigned long", and "long long").
_FIELD_RE = re.compile(
    r"^\s*((?:\w+\s+)*\w+(?:\s+_Complex)?)\s+(\w+)\s*;\s*$",
    re.MULTILINE,
)

# Inline step: "static inline RET <comp>_step([const] <comp>_state_t *state, ARG x)".
# ``const`` is optional — a Welford-style step that mutates state through
# the pointer drops the qualifier.
_STEP_RE = re.compile(
    r"static\s+inline\s+([\w\s]+?)\s*"
    r"(\w+)_step\s*\(\s*"
    r"(?:const\s+)?\w+_state_t\s*\*\s*\w+\s*,?\s*"
    r"([^)]*)\)",
    re.MULTILINE,
)

# create signature: "<comp>_state_t *<comp>_create(...);"
_CREATE_RE = re.compile(
    r"(\w+)_state_t\s*\*\s*\w+_create\s*\(\s*([^)]*)\)\s*;",
)

# In <comp>_core.c's reset body: ``state->FIELD = DEFAULT;``.  Captures
# the field name and the literal we should use as the Python ctor default.
_RESET_ASSIGN_RE = re.compile(
    r"state->(\w+)\s*=\s*([^;]+);",
)

# ── Phase 3b patterns ─────────────────────────────────────────────────────────

# Forward-declared struct (opaque state — no body in header):
#   typedef struct <comp>_state_t <comp>_state_t;
_OPAQUE_FWD_RE = re.compile(
    r"typedef\s+struct\s+(\w+)_state_t\s+\1_state_t\s*;",
)

# Getter declaration:
#   <ctype>  <comp>_get_<field>(const <comp>_state_t *state);
_GETTER_DECL_RE = re.compile(
    r"^\s*([\w\s]+?)\s+(\w+)_get_(\w+)\s*\(\s*(?:const\s+)?\w+_state_t\s*\*[^)]*\)\s*;",
    re.MULTILINE,
)

# A getter that can fail (gh-2538): an int status, the value through *out.
#   int  <comp>_get_<field>(const <comp>_state_t *state, <ctype> *out);
_STATUS_GETTER_DECL_RE = re.compile(
    r"^\s*int\s+(\w+)_get_(\w+)\s*\(\s*(?:const\s+)?\w+_state_t\s*\*\s*\w*"
    r"\s*,\s*([\w\s]+?)\s*\*\s*\w+\s*\)\s*;",
    re.MULTILINE,
)

# Setter declaration:
#   void  <comp>_set_<field>(<comp>_state_t *state, <ctype> val);
_SETTER_DECL_RE = re.compile(
    r"^\s*void\s+(\w+)_set_(\w+)\s*\(\s*\w+_state_t\s*\*[^,)]+,\s*([\w\s]+?)\s+\w+\s*\)\s*;",
    re.MULTILINE,
)

# Variable-output max_out sibling:
#   size_t  <comp>_<verb>_max_out(<comp>_state_t *state);
_MAX_OUT_DECL_RE = re.compile(
    r"size_t\s+(\w+)_(\w+)_max_out\s*\(\s*(?:const\s+)?\w+_state_t\s*\*[^)]*\)\s*;",
    re.MULTILINE,
)

# General method declaration — everything of the form:
#   <RET>  <comp>_<verb>(<comp>_state_t *state[, <single-scalar-arg>]);
# We only try to parse methods whose arg list (after the state pointer) is
# either empty or a single simple scalar.  Anything more complex is skipped.
_SIMPLE_METHOD_RE = re.compile(
    r"^\s*([\w\s\*]+?)\s+(\w+)_(\w+)\s*\(\s*(?:const\s+)?\w+_state_t\s*\*\s*\w+"
    r"(?:\s*,\s*([\w\s]+?)\s+\w+)?\s*\)\s*;",
    re.MULTILINE,
)

# Variable-output method: size_t <comp>_<verb>(state *s[, in_t in], out_t *out);
# Captures comp, verb, and optionally the scalar input type.
_VAR_OUT_DECL_RE = re.compile(
    r"size_t\s+(\w+)_(\w+)\s*\(\s*(?:const\s+)?\w+_state_t\s*\*\s*\w+"
    r"(?:\s*,\s*([\w\s]+?)\s+\w+)?"  # optional scalar input arg
    r"\s*,\s*[\w\s]+?\*\s*\w+\s*\)\s*;",  # mandatory output pointer (any ptr)
    re.MULTILINE,
)

# ── Lifecycle verbs that the parser skips when collecting custom methods ──────
_LIFECYCLE_VERBS: frozenset[str] = frozenset(
    {"create", "destroy", "reset", "step", "steps", "step_batch"}
)


def _normalize_ctype(s: str) -> str:
    """Collapse internal whitespace; map ``float complex`` back to
    ``float _Complex`` so it matches ``_CTYPE_META`` keys.
    """
    s = " ".join(s.strip().split())
    if s.endswith("complex") and "_Complex" not in s:
        s = s.replace("complex", "_Complex")
    return s


def _state_struct(source: str, where: str) -> "tuple[str, str] | None":
    r"""``(body, comp)`` of the ``typedef struct {...} <comp>_state_t;``.

    The struct is found by jm's one struct walk (`_docstring._struct_bodies`)
    on `_docsync._structure`'s reading of the header (gh-3004), so a struct
    or union nested in it does not end it. A regex that stopped at the first
    ``}`` refused such a header as having no state struct (gh-3007). *body*
    is read on the same mask: comments, preprocessor lines and ``#if 0``
    regions are blank. A body the preprocessor splits is refused, naming
    *where* it was read from.

    >>> _state_struct("typedef struct { union { int i; } u; } a_state_t;",
    ...               "a.h")
    (' union { int i; } u; ', 'a')
    >>> _state_struct("typedef struct { int i; } other_t;", "a.h") is None
    True
    """
    s = _structure(source)
    for names, start, body in _struct_bodies(s.mask):
        named = _STATE_NAME_RE.match(names[-1]) if names else None
        if named and s.mask.startswith("typedef", start):
            comp = named.group(1)
            opening = _STRUCT_OPEN_RE.match(s.mask, start)
            _body_end(
                s, opening.end() - 1, f"the state struct of {comp}", where
            )
            return body, comp
    return None


def _split_nested(body: str) -> "tuple[str, list[str]]":
    """*body* with every nested aggregate member blanked, and what each is.

    A member declared with its own braces -- a ``struct``, ``union`` or
    ``enum`` written inside the state struct -- has no scalar type for jm to
    bind. It is described for the refusal that names it, and blanked so the
    fields beside it are read as before and none of its own members is taken
    for one of the state's.

    Parameters
    ----------
    body : str
        The state struct's body, on a code mask.

    Returns
    -------
    flat : str
        *body* with those members blank, newlines kept.
    nested : list of str
        One description per member: its declared names, or, for an
        anonymous one, the names it puts into the state struct.

    Examples
    --------
    >>> flat, nested = _split_nested(
    ...     "int a; union { int i; float f; } u; struct { int x; }; int b;")
    >>> flat.split()
    ['int', 'a;', 'int', 'b;']
    >>> nested
    ["nested union 'u'", "anonymous struct holding 'x'"]
    """
    flat = body
    nested: "list[str]" = []
    # The members one at a time, by the item cutter jm reads C with.
    for item in _top_level_items(body):
        member = _NESTED_RE.search(item.text)
        if not member:
            continue
        kind, inside, declarators = member.groups()
        # `} a[2], *b;`: each declarator's name, less what follows it.
        names = [
            ids[-1]
            for part in declarators.split(",")
            if (
                ids := re.findall(r"[A-Za-z_]\w*", re.split(r"[\[:]", part)[0])
            )
        ]
        if names:
            nested.append(f"nested {kind} " + ", ".join(map(repr, names)))
        else:
            held = _MEMBER_NAME_RE.findall(inside)
            nested.append(
                f"anonymous {kind} holding " + ", ".join(map(repr, held))
            )
        blank = "".join("\n" if c == "\n" else " " for c in item.text)
        flat = flat.replace(item.text, blank, 1)
    return flat, nested


def parse_header(path: Path) -> dict:
    """Extract component shape from a header following the jm template contract.

    Returns a dict with keys::

        component   str
        fields      list of (name, ctype) — scalar fields in struct order
        arg_type    str   (scalar C type, e.g. "float _Complex")
        return_type str
        properties  list of {"name", "type", "writable"} dicts
        methods     list of {"name", "arg_type", "return_type", "variable_output"} dicts
        init_params list of (name, ctype, default) triples — ctor params not
                    matching a state field (best-effort; empty if not parseable)
        is_opaque   bool — True when state is forward-declared (no struct body)

    Raises ``ValueError`` when the header cannot be parsed at all (e.g. no
    state struct, missing step()).  Skips individual methods it cannot parse
    without raising.
    """
    import warnings

    # gh-3004: every pattern below reads code, so a brace or a declaration
    # in a comment is not one.
    source = path.read_text(encoding="utf-8")
    text = _code_mask(source)

    # ── Detect opaque (forward-decl only, no struct body) ─────────────────
    m_opaque = _OPAQUE_FWD_RE.search(text)
    state = _state_struct(source, str(path))
    is_opaque = bool(m_opaque) and state is None

    if is_opaque:
        comp = m_opaque.group(1)
        fields: list[tuple[str, str]] = []
    else:
        if state is None:
            raise ValueError(
                f"{path}: no `typedef struct {{ ... }} <comp>_state_t;` block"
            )
        struct_body, comp = state
        struct_body, nested = _split_nested(struct_body)
        for member in nested:
            warnings.warn(
                f"jm bind: not binding {member} of the state struct of"
                f" '{comp}': jm binds scalar fields only",
                stacklevel=2,
            )

        field_pairs = _FIELD_RE.findall(struct_body)
        if not field_pairs:
            raise ValueError(
                f"{path}: state struct has no parseable scalar fields"
                + (f"; not bound: {', '.join(nested)}" if nested else "")
            )
        fields = []
        for raw_ct, name in field_pairs:
            ct = _normalize_ctype(raw_ct)
            if ct not in T._CTYPE_META:
                raise ValueError(
                    f"{path}: field '{name}': unsupported type '{ct}'"
                    f" — use TOML for opaque/pointer fields"
                )
            fields.append((name, ct))

    field_names: frozenset[str] = frozenset(n for n, _ in fields)

    # ── Step signature ─────────────────────────────────────────────────────
    m_step = _STEP_RE.search(text)
    if not m_step:
        raise ValueError(
            f"{path}: no inline `static inline <RET> <comp>_step(...)` found"
        )
    ret_raw, step_comp, arg_decl = (
        m_step.group(1),
        m_step.group(2),
        m_step.group(3),
    )
    if step_comp != comp:
        raise ValueError(
            f"{path}: step prefix '{step_comp}' != state prefix '{comp}'"
        )
    return_type = _normalize_ctype(ret_raw)
    if return_type not in T._CTYPE_META:
        raise ValueError(
            f"{path}: step return type '{return_type}' not supported"
        )

    arg_decl_norm = " ".join(arg_decl.strip().split())
    arg_parts = arg_decl_norm.rsplit(" ", 1)
    if len(arg_parts) != 2:
        raise ValueError(f"{path}: cannot parse step arg from '{arg_decl}'")
    arg_type = _normalize_ctype(arg_parts[0])
    if arg_type not in T._CTYPE_META:
        raise ValueError(f"{path}: step arg type '{arg_type}' not supported")

    # ── Init_params: ctor params not matching a state field name ──────────
    init_params: list[tuple[str, str, str]] = []
    m_create = _CREATE_RE.search(text)
    if m_create and m_create.group(1) == comp:
        raw_params = m_create.group(2).strip()
        if raw_params and raw_params != "void":
            for raw_param in raw_params.split(","):
                raw_param = raw_param.strip()
                parts = raw_param.rsplit(None, 1)
                if len(parts) == 2:
                    ptype = _normalize_ctype(parts[0])
                    pname = parts[1].lstrip("*").strip()
                    if pname not in field_names and ptype in T._CTYPE_META:
                        zero = T._CTYPE_META[ptype]["zero"]
                        init_params.append((pname, ptype, zero))

    # ── Properties: getter/setter declaration pairs ────────────────────────
    getters: dict[str, str] = {}  # field_name -> ctype
    # gh-2538: getters declared as `int <comp>_get_<p>(state, T *out)` are
    # status getters of a T property, not getters of an int one. Read first,
    # so the plain pass below, which also matches them, cannot claim them.
    status_getters: set[str] = set()
    for m in _STATUS_GETTER_DECL_RE.finditer(text):
        gcomp, field, out_raw = m.group(1), m.group(2), m.group(3)
        ct = _normalize_ctype(out_raw)
        if gcomp == comp and ct in T._CTYPE_META:
            getters[field] = ct
            status_getters.add(field)
    for m in _GETTER_DECL_RE.finditer(text):
        ret, gcomp, field = m.group(1), m.group(2), m.group(3)
        if gcomp != comp or field in status_getters:
            continue
        ct = _normalize_ctype(ret)
        if ct in T._CTYPE_META:
            getters[field] = ct

    setters: set[str] = set()  # field names with a setter
    for m in _SETTER_DECL_RE.finditer(text):
        scomp, field = m.group(1), m.group(2)
        if scomp == comp:
            setters.add(field)

    # State-field getters/setters are generated by make_state_ctx; only
    # include getters for fields that are NOT in the state struct.
    properties: list[dict] = [
        {
            "name": field,
            "type": ct,
            "writable": field in setters,
            **({"getter_status": True} if field in status_getters else {}),
        }
        for field, ct in getters.items()
        if field not in field_names
    ]

    # ── Variable-output: _max_out sibling declarations ─────────────────────
    var_output_verbs: set[str] = set()
    for m in _MAX_OUT_DECL_RE.finditer(text):
        if m.group(1) == comp:
            var_output_verbs.add(m.group(2))

    # ── Custom methods: remaining <comp>_<verb> declarations ──────────────
    # Collect verbs already claimed (lifecycle, getters, setters, max_out
    # siblings, and any variant of "steps" the template generates).
    claimed: set[str] = set(
        _LIFECYCLE_VERBS
        | {f"get_{f}" for f in getters}
        | {f"set_{f}" for f in setters}
        # The VERB's name, read off the header: a Python-face spelling.
        | {f"{name}_max_out" for name in var_output_verbs}
        | {"steps", "step_batch", "max_out"}
    )

    methods: list[dict] = []
    for m in _SIMPLE_METHOD_RE.finditer(text):
        ret_raw_m, mcomp, verb, arg_raw = (
            m.group(1),
            m.group(2),
            m.group(3),
            m.group(4),
        )
        if mcomp != comp or verb in claimed:
            continue
        claimed.add(verb)

        ret_ct = _normalize_ctype(ret_raw_m)
        if ret_ct not in T._CTYPE_META and ret_ct != "void":
            warnings.warn(
                f"jm bind: skipping method '{mcomp}_{verb}' — "
                f"return type '{ret_ct}' not in type allowlist",
                stacklevel=2,
            )
            continue

        # Arg type: group(4) captures only the type token (the identifier
        # is consumed by \s+\w+ in the regex and not captured).
        if arg_raw is None:
            marg = "void"
        else:
            marg = _normalize_ctype(arg_raw.strip())
            if marg not in T._CTYPE_META and marg != "void":
                warnings.warn(
                    f"jm bind: skipping method '{mcomp}_{verb}' — "
                    f"arg type '{marg}' not in type allowlist "
                    f"(use TOML for array or multi-param methods)",
                    stacklevel=2,
                )
                continue

        entry: dict = {
            "name": verb,
            "arg_type": marg,
            "return_type": ret_ct,
        }
        if verb in var_output_verbs:
            entry["variable_output"] = True
        methods.append(entry)

    # ── Second pass: variable-output methods with output-pointer signatures ──
    # Pick up verbs detected by _MAX_OUT_DECL_RE that _SIMPLE_METHOD_RE
    # missed (e.g. comp_verb(state, in_t x, out_t *out) — two args after
    # state exceeds the simple pattern).
    already_emitted: set[str] = {m["name"] for m in methods}
    for verb in sorted(var_output_verbs):
        if verb in already_emitted or verb in claimed:
            continue
        # Try the variable-output-specific pattern.
        decl_re = re.compile(
            rf"size_t\s+{re.escape(comp)}_{re.escape(verb)}\s*"
            rf"\(\s*(?:const\s+)?\w+_state_t\s*\*\s*\w+"
            rf"(?:\s*,\s*([\w\s]+?)\s+\w+)?"  # optional scalar in
            rf"\s*,\s*[\w\s]+?\*\s*\w+\s*\)\s*;",
            re.MULTILINE,
        )
        m_vo = decl_re.search(text)
        if m_vo is None:
            continue
        in_raw = m_vo.group(1)
        if in_raw is None:
            vo_arg = "void"
        else:
            vo_arg = _normalize_ctype(in_raw.strip())
            if vo_arg not in T._CTYPE_META:
                vo_arg = "void"  # fall back; renderer will use void-arg shape
        methods.append(
            {
                "name": verb,
                "arg_type": vo_arg,
                "return_type": "void",  # variable-output: actual element type
                # comes from the out pointer, which we don't parse here;
                # the renderer uses the `variable_output` flag to allocate
                # the buffer and return a numpy view.
                "variable_output": True,
            }
        )

    return {
        "component": comp,
        "fields": fields,
        "arg_type": arg_type,
        "return_type": return_type,
        "properties": properties,
        "methods": methods,
        "init_params": init_params,
        "is_opaque": is_opaque,
    }


def parse_reset_defaults(core_c: Path) -> dict[str, str]:
    """Pull ``state->FIELD = DEFAULT;`` literals out of ``<comp>_reset``.

    Returns an empty dict when the file is absent or the reset body
    cannot be located — callers should fall back to the type's zero
    literal.  This is a best-effort enhancement, not a hard requirement.
    """
    if not core_c.exists():
        return {}
    text = core_c.read_text(encoding="utf-8")
    # The reset function's body, its braces matched on code alone (gh-3004).
    code = _structure(text).mask
    found = _functions(code, r"\w+_reset")
    if not found or found[0].close < 0:
        return {}
    out = {}
    for m in _RESET_ASSIGN_RE.finditer(code, found[0].brace, found[0].close):
        # The value as written (a char literal is blank on the mask), less
        # the comments around it.
        value = m.group(2)
        start = m.start(2) + len(value) - len(value.lstrip())
        out[m.group(1)] = text[start : m.start(2) + len(value.rstrip())]
    return out


def _read_pkg(root: Path) -> str:
    """Read the project package name from pyproject.toml.

    Falls back to the project directory name when pyproject is absent.
    """
    pp = root / "pyproject.toml"
    if pp.exists():
        try:
            import tomllib
        except ModuleNotFoundError:  # Python < 3.11
            import tomli as tomllib

        with pp.open("rb") as fh:
            data = tomllib.load(fh)
        name = data.get("project", {}).get("name")
        if name:
            return name.replace("-", "_")
    return root.name.replace("-", "_")


def _build_ctx(
    comp: str,
    parsed: dict,
    pkg: str,
    owner: "INC.Owner",
    defaults: dict[str, str] | None = None,
    doc_blocks: dict | None = None,
) -> dict:
    """Build the same context dict ``_init.run`` produces for a component.

    *doc_blocks* — the sacred header's parsed create() Doxygen (filtered of
    scaffold boilerplate), so the class docstring enriches from a hand-written
    ``@brief``/``@param`` exactly like every other regeneration path. ``None``
    yields the generic ``"<Component> component."`` summary.
    """
    ctx = _make_component_ctx(comp, owner)
    ctx.update(
        {
            "package": pkg,
            "PACKAGE": pkg.upper(),
            "project": pkg.replace("_", "-"),
            "project_underscore": pkg,
            "version": "0.0.0",
        }
    )

    arg_type = parsed["arg_type"]
    return_type = parsed["return_type"]
    is_opaque = parsed.get("is_opaque", False)
    init_params = parsed.get("init_params", [])

    # State vars: (name, ctype, default).  Prefer the literal extracted
    # from <comp>_core.c's reset() body; fall back to the type's zero
    # literal when reset isn't parseable.
    defaults = defaults or {}
    state_vars = [
        (name, ct, defaults.get(name, T._CTYPE_META[ct]["zero"]))
        for name, ct in parsed["fields"]
    ]
    # gh-1882: whose reset() this is, the question every other path reads
    # off the manifest's `reset_impl`. bind has no manifest, so it reads the
    # body itself: a field `<comp>_reset` does not assign is one it keeps
    # (or one jm could not parse), and "reset restores defaults" would be a
    # claim about it. jm's own body assigns every field, so a project it
    # scaffolded answers exactly as `jm apply` does. `no_reset` is a
    # manifest key bind has never read, so it is not an input here.
    reset_keeps = any(name not in defaults for name, _ in parsed["fields"])
    authors_reset = Ctx.reset_is_authors(
        reset_impl=reset_keeps, init_params=init_params, no_reset=False
    )

    ctx.update(Ctx.make_sample_ctx(arg_type, return_type))
    ctx.update(
        Ctx.make_state_ctx(
            ctx["component"],
            ctx["Component"],
            state_vars,
            no_state=is_opaque,
            init_params=init_params,
            reset_impl=reset_keeps,  # gh-1882, derived above
            # gh-676/gh-644: bind reflects the header, so the built-ins'
            # documentation is exactly what it should be reading -- and it
            # writes the same _ext.c apply does, so anything it does not
            # derive shows up as a round-trip divergence.
            doc_blocks=doc_blocks,
            csym=ctx["csym"],
        )
    )
    ctx.update(Ctx.make_perf_ctx(False))
    ctx.update(
        Ctx.make_step_ctx(ctx, arg_type, return_type, doc_blocks=doc_blocks)
    )
    ctx.update(
        Ctx.make_methods_ctx(
            ctx["component"],
            ctx["Component"],
            parsed.get("methods", []),
            pkg=pkg,
            py_create_args=ctx.get("py_create_args", ""),
            no_state=is_opaque,
            serializable=C._truthy(parsed.get("serializable")),
            # Enrich method docstrings from the header's Doxygen (same as the
            # module path); None -> generic stub, unchanged.
            doc_blocks=doc_blocks,
            csym=ctx["csym"],
        )
    )
    ctx.update(
        Ctx.make_properties_ctx(
            ctx["component"],
            ctx["Component"],
            parsed.get("properties", []),
            frozenset(n for n, _, _ in state_vars),
            # gh-519: no `enums=` here. `bind` reflects a hand-written _core.h,
            # not the manifest, so there is no [[enum]] registry in scope and
            # `parsed` properties never carry an `enum` key. Leaving the
            # default (None) means enum support is simply absent on this path
            # and the render stays byte-identical (same reasoning as the
            # empty make_warnings_ctx below).
            # Enrich property docstrings from the getter's @brief (same as the
            # module path); None -> generic, unchanged.
            doc_blocks=doc_blocks,
            csym=ctx["csym"],
        )
    )
    # gh-481: `bind` reflects a hand-written _core.h rather than the manifest,
    # and a warning condition is authored intent — not recoverable from a
    # header. So this resolves empty, rendering exactly as `bind` did before.
    # Declaring warnings on a bound component would mean teaching `parse` to
    # carry them; not wired today.
    ctx.update(Ctx.make_warnings_ctx(ctx["component"], ctx["Component"], []))
    # gh-482: same reasoning — a create_error is authored intent, not something
    # recoverable from a header, so `bind` renders the MemoryError fallback
    # exactly as it did before.
    ctx.update(Ctx.make_errors_ctx(ctx["component"], csym=ctx["csym"]))
    # gh-541/gh-544: same reasoning again — a destructor's Python name and
    # whether its status is fatal are authored intent, not something a header
    # reflects. `bind` therefore renders the undeclared default, which is the
    # text it produced before this feature existed. Re-run with the settled
    # ComponentW so the PyMethodDef entry names the right static function.
    # gh-856: no spec is passed here by design (see above), so there is no
    # `exit` to resolve and [] is the truth rather than a stand-in.
    ctx.update(
        Ctx.make_destroy_ctx(
            ctx["component"],
            ctx["ComponentW"],
            None,
            [],
            csym=ctx["csym"],
            lends=False,
        )
    )

    # gh-1208 left these two `from {pkg} import` lines BARE on purpose.
    # `bind` writes the standalone layout unconditionally --
    # `native/src/<comp>/<comp>_ext.c` and `src/<pkg>/<comp>.pyi`, see `run()`
    # below -- so within the files it emits, the bare form is the one that
    # imports. It does not consult module membership at all, which is a
    # separate limitation and not something a module segment here would fix:
    # adding one would name a path whose `.so` bind never wrote.
    # Class docstring via the one shared builder (identical to _init.run and the
    # module path), enriched from the header's create() @brief/@param when
    # doc_blocks are supplied.
    _doc_args = (
        comp,
        ctx["Component"],
        state_vars,
        is_opaque,
        init_params,
        f"from {pkg} import {ctx['Component']}",
        ctx.get("py_create_args", ""),
    )
    _doc_kw = dict(doc_blocks=doc_blocks, csym=ctx["csym"])
    ctx["class_docstring"] = S.class_docstring_block(
        *_doc_args, custom_reset=authors_reset, **_doc_kw
    )
    # gh-676/gh-644: the runtime class docstring, on the predicate every
    # other regeneration path uses (`_stubs.class_doc_authored`, gh-2401).
    # bind reads the header alone, so without this it rendered the seeded
    # default while `jm apply` rendered the author's create() @brief -- and
    # the two write the SAME file, so the example's bind round-trip caught
    # them disagreeing. gh-642: the whole class block, from the same builder
    # that produced `class_docstring` above.
    if S.class_doc_authored(*_doc_args, custom_reset=authors_reset, **_doc_kw):
        ctx["tp_doc"] = _build_ml_doc(
            S.class_runtime_doc(
                *_doc_args, custom_reset=authors_reset, **_doc_kw
            )
        )
    return ctx


def refuse_declared(root: Path, component: str) -> None:
    """Refuse *component* when the project's manifest declares it (gh-2072).

    `bind` renders ``<comp>_ext.c`` and the ``.pyi`` from the header alone.
    A component the manifest declares already has a binding, and an owner
    for it: `jm apply`, which renders it from the manifest. Much of what the
    manifest declares -- a warning, a ``create()`` error, a record type --
    is nothing a header says, so a second render from the header drops it,
    and the next `apply` rewrites both files back. This names the two
    commands that render it from the manifest instead.

    One predicate for both modes: ``--check`` would otherwise compare the
    file on disk with a render nothing ships. A header the manifest does
    not declare -- or one in a project with no manifest at all -- is what
    `bind` is for, and passes.

    Raises
    ------
    Refusal
        When the manifest declares *component*: before `run` reads anything
        else, so nothing is written.
    """
    from ._report import Refusal

    # The project `run` renders for is *root*'s manifest, or none (`owner`
    # there). Read fresh, not through `_incpath`'s cache: that is keyed on
    # just-makeit.toml alone, and a component lives in a fragment.
    from ._regenerate import rebuild_route

    manifest = root / C.FILENAME
    if not manifest.is_file():
        return
    cfg = C.load(root)
    if component not in C.components(cfg):
        return
    # gh-2117: an object in a `no_generate` module has no binding of jm's
    # to rebuild, and `jm regenerate` refuses it; the route is the hand.
    if C.hand_written_module(cfg, component) is not None:
        raise Refusal(
            f"the manifest declares '{component}', and its binding is"
            " yours: `jm bind` would write a second one beside it."
            f" {rebuild_route(cfg, component)}"
        )
    raise Refusal(
        f"the manifest declares '{component}', so `jm apply` owns its"
        " binding: `jm bind` renders from the header alone and would drop"
        " what only the manifest says (warnings, errors, records)."
        f" {rebuild_route(cfg, component)} Or run `jm apply`."
    )


def ext_c(root: Path, component: str) -> Path:
    """The ``_ext.c`` `bind` writes for *component*, and ``--check`` reads.

    One spelling for both modes: the standalone layout, which `bind` writes
    unconditionally (see :func:`_build_ctx`).
    """
    return INC.src_path(root, component) / f"{component}_ext.c"


def _layout(root: Path, component: str, pkg: str) -> "INC.Owner":
    """The project *component*'s header is bound into, as its header
    layout knows it (gh-1583, gh-1895).

    *root* itself when it holds a manifest: its schema says the layout. A
    tree with none -- a bare ``native/`` -- is in the layout its header is
    found in, so each layout `_incpath` knows is asked where the header
    would be, and the one that holds it answers. Reading no manifest as
    the legacy layout (what `_incpath.manifest` does with ``{}``) looked
    for a header no current `jm new` writes there, and the render then
    spelled the other layout's ``#include``.

    Raises
    ------
    Refusal
        When no layout holds the header, or both do: then nothing says which
        header is *component*'s.
    """
    from ._report import Refusal

    if (root / C.FILENAME).is_file():
        if not INC.core_h(root, component).is_file():
            raise Refusal(f"header not found: {INC.core_rel(component, root)}")
        return root
    owners = INC.layouts(pkg)
    held = [o for o in owners if INC.core_h(root, component, o).is_file()]
    if len(held) == 1:
        return held[0]
    paths = " and ".join(INC.core_rel(component, o) for o in owners)
    if not held:
        raise Refusal(f"header not found: neither of {paths} exists")
    raise Refusal(
        f"both {paths} exist, and with no {C.FILENAME} to say which header"
        f" layout this tree is in, `jm bind` cannot tell which is"
        f" '{component}'s: remove the stale one."
    )


def _stem_owner(
    owner: "INC.Owner", component: str, declared: str
) -> "INC.Owner":
    """*owner*, carrying the ``c_prefix`` a header with no manifest beside
    it declares (gh-1895).

    A manifest says its own prefix, so *owner* is returned as is when it is
    one. With none, the header's ``<stem>_state_t`` is the only word on it:
    `_csym.implied_prefix` reads *declared* back to a prefix, which the
    caller then holds to `_csym.stem` like any other. A stem no prefix
    derives leaves *owner* bare, and that check refuses it.
    """
    if not isinstance(owner, dict):
        return owner
    p = CSYM.implied_prefix(declared, component)
    if not p:
        return owner
    return {**owner, "project": {**owner["project"], "c_prefix": p}}


def run(root: Path, component: str, *, write: bool = True) -> str:
    """Reflect ``<component>_core.h`` and (optionally) write ``_ext.c``.

    Returns the rendered text either way so tests and ``--check`` mode
    can compare without touching the filesystem. A component the manifest
    declares is refused first, in both modes (:func:`refuse_declared`).

    With no manifest the project is read off the tree (gh-1895): the header
    layout from where the header is (:func:`_layout`), the ``c_prefix`` from
    the stem it declares (:func:`_stem_owner`). One owner then answers the
    header's path, the symbol-stem check and the render.
    """
    from ._report import Refusal

    refuse_declared(root, component)
    pkg = _read_pkg(root)
    owner = _layout(root, component, pkg)
    header = INC.core_h(root, component, owner)

    try:
        parsed = parse_header(header)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        print(
            "hint: jm bind handles scalar-state and opaque-state components"
            " following the template contract. For array args, multi-param"
            " methods, or non-standard naming, add those entries to TOML and"
            " use `jm apply`. See docs/developers/bind-design.md.",
            file=sys.stderr,
        )
        sys.exit(1)

    # The header spells its symbols with the SYMBOL stem (gh-1591): under a
    # c_prefix, `running_stats`'s are `my_stats_running_stats_*`. Comparing
    # against the bare name refused every prefixed project's own header.
    owner = _stem_owner(owner, component, parsed["component"])
    want = CSYM.stem(owner, component)
    if parsed["component"] != want:
        raise Refusal(
            f"header declares component '{parsed['component']}',"
            f" but you asked for '{component}'"
            + (f" (symbols `{want}_*`)." if want != component else ".")
        )

    # gh-2926: no manifest declares this component, so `load` has not been
    # asked about the names bind derives from it.
    reserved = CSYM.reserved_errors({**INC.manifest(owner), component: {}})
    if reserved:
        raise Refusal.of(reserved)

    core_c = INC.src_path(root, component) / f"{component}_core.c"
    defaults = parse_reset_defaults(core_c)
    # The header's create() Doxygen (filtered of scaffold boilerplate) enriches
    # the class docstring on bind, matching every other regeneration path --
    # read through the same owner, so its stem is the header's (gh-1895).
    from ._object import _load_doc_blocks

    doc_blocks = _load_doc_blocks(root, component, owner=owner)
    ctx = _build_ctx(component, parsed, pkg, owner, defaults, doc_blocks)
    ctx.update(INC.ctx_slots(owner))
    text = R.render(R.COMPONENT_EXT_C, ctx)

    if write:
        out = ext_c(root, component)
        out.parent.mkdir(parents=True, exist_ok=True)
        verb = "update" if out.exists() else "create"
        _textio.write_text(out, text)
        print(f"  {verb}  {out}")

        pyi = root / "src" / pkg / f"{component}.pyi"
        if pyi.exists() or (root / "src" / pkg).is_dir():
            pyi_text = R.render_component_pyi(ctx)
            # gh-428: a hand-written .pyi member has no header declaration
            # for bind to reconstruct, so the splice carries it across. The
            # component is undeclared (`refuse_declared`), so no
            # `manual_stub` row names its class: what survives is each
            # `# jm:hand` member, which needs no manifest. The splice still
            # takes one -- it is the one entry point every stub writer
            # shares, gh-765's check included.
            if pyi.exists():
                cfg_path = root / C.FILENAME
                old_cfg = C.load(root) if cfg_path.exists() else {}
                pyi_text = S._splice_manual_stub_bodies(
                    old_cfg,
                    pyi.read_text(encoding="utf-8"),
                    pyi_text,
                    path=pyi,
                )
            pyi.parent.mkdir(parents=True, exist_ok=True)
            verb = "update" if pyi.exists() else "create"
            _textio.write_text(pyi, pyi_text)
            print(f"  {verb}  {pyi}")
    return text


def check(root: Path, component: str) -> int:
    """``jm bind <component> --check``: is the ``_ext.c`` on disk the one
    `bind` would write? Returns the exit code; writes nothing.

    A binding that is not there at all is a finding like a stale one, not a
    crash (gh-2101): each prints one ``error:`` line naming what `jm bind`
    would do about it. Everything :func:`run` refuses -- a declared
    component, a header it cannot find or read -- it refuses here too,
    before the file on disk is looked at.

    Returns
    -------
    int
        0 when the file matches the render, 1 when it is absent or differs.
    """
    rendered = run(root, component, write=False)
    path = ext_c(root, component)
    rel = path.relative_to(root).as_posix()
    if not path.is_file():
        print(
            f"error: {rel} does not exist: `jm bind {component}` would write"
            f" it from {component}_core.h",
            file=sys.stderr,
        )
        return 1
    if path.read_text(encoding="utf-8") != rendered:
        print(
            f"error: {rel} is out of date with {component}_core.h: run"
            f" `jm bind {component}` to rewrite it",
            file=sys.stderr,
        )
        return 1
    print(f"  ok  {path.name} matches {component}_core.h")
    return 0
