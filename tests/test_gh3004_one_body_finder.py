"""gh-3004: jm has ONE function-body finder, `_docsync._functions`.

Several grew: a house-style header regex, a second one for ``static``
functions (gh-2948), a backwards scan from each brace, a ``) {`` search, and
more. Each decided for itself what a definition is and where its body ends,
so a brace in a string, or a layout one of them did not know, was fixed in
one and left in the others.

All of them are now views of `_docsync._functions`. This reads jm's source
and refuses the ways a second one gets written: matching braces by hand,
calling `_match_brace`, or a regex running from a parameter list to a
brace. What does one of those for something other than finding a function is
listed below with what it reads; an entry nothing uses any more fails too,
so the list only shrinks.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_PKG = Path(__file__).resolve().parent.parent / "src" / "just_makeit"

#: The finder itself and the brace reading under it.
FINDER = {
    "_docsync.py": {
        "_functions",
        "_match_brace",
        "_profile",
        "_structure",
        "_body_end",
    },
}

#: ``file: {function or module-level name: what it reads instead}``.
ALLOWED: "dict[str, dict[str, str]]" = {
    # Not C.
    "_apply.py": {"_listed_source": "a CMake ${VAR}"},
    "_createonly.py": {"_renames": "a {placeholder} in a file name"},
    "_pyfmt.py": {"_split_top_level": "brackets of generated Python"},
    # C, but no function and its body.
    "_context/_parse.py": {"INT_RANGE_GUARD_RE": "jm's `if` guard block"},
    "_context/_state.py": {
        "family_declarations": "an emptied body, to a `;`",
    },
    "_csym.py": {
        "_file_scope": "blanks every brace body, to read file scope",
        "__init__": "pairs every bracket token",
        "_in_body": "which bracket a token sits in",
        "declarator": "struct members and declared names",
        "_call_arg": "arguments of a macro call",
        "_inline_tables": "TOML inline tables",
    },
    "_ctorsig.py": {
        "_SIGNATURE": "parameter lists of declarations and definitions;"
        " no body is read",
    },
    "_docstring.py": {
        "_decl_name": "the name in one declaration",
        "_struct_bodies": "struct bodies",
    },
    "_docsync.py": {
        "_entry_spans": "initializer entries",
        "_field_spans": "initializer fields",
        "_doc_slots": "method and getset tables",
        "_record_doc_slots": "record descriptor tables",
        "_docless_entries": "table rows",
        "_insert_tp_doc": "the type object's initializer",
        "_tp_doc_span": "the type object's initializer",
        "transplant_state_triplet": "the method table",
        "_array_names": "tables",
        "_splice_rows": "table rows",
        "_row_bodies": "table rows",
        "_REFUSAL_VALUE_RE": "jm's `if` check inside a wrapper",
        "_array_items": "one array's initializer",
        "_enum_blocks": "tokens of jm's emitted enum blocks",
        "_reverse_loops": "tokens of jm's emitted enum loop",
        "_record_shapes": "record tables",
        "_diagnostic_shapes": "diagnostic tables",
        "_splice_first_array": "tables",
        "_splice_type_slot": "the type object's initializer",
        "_file_scope_decls": "an initialised static, to its `;`",
        "transplant_missing_bindings": "tables",
        "_drop_empty_array": "tables",
        "fragment_units": "tables",
    },
    "_inflight.py": {"_RECHECK_BLOCK_RE": "jm's `if` block"},
    "_init.py": {"_decl_start": "the statement boundary before a name"},
    "_method.py": {
        "_is_method_stub": "whether a body ends between a marker and a"
        " definition",
    },
    "_object.py": {
        "_top_level_items": "cuts a file into items; which `}` ends a"
        " function is `_functions`'",
    },
    "_projversion.py": {
        "_lib_c_re": "one version string, read only from exactly one match",
    },
    "_stubs.py": {"method_table_flags": "the method table"},
}

_BRACES = ("{", "}")
_SEARCHES = ("find", "rfind", "index", "rindex")
#: A pattern running from a parameter list's `)` to a body's `{`, or asking
#: which of `{` and `;` comes first.
_TO_BODY = re.compile(
    r"\\\)(?:\\s[*+?]?|\\n|\[[^\]]*\][*+?]?|\((?:\?:)?[^()]*\)[*+?]?)*"
    r"(?:\\\{|\(\[[;{]{2}\]\))"
)


def _strings(node: ast.AST) -> "list[str]":
    return [
        k.value
        for k in ast.walk(node)
        if isinstance(k, ast.Constant) and isinstance(k.value, str)
    ]


def _how(node: ast.AST) -> "str | None":
    """The way *node* is part of a body finder, or None."""
    if isinstance(node, ast.Compare):
        for side in (node.left, *node.comparators):
            for text in _strings(side):
                if len(text) <= 4 and set(text) & set(_BRACES):
                    return "compares a brace"
    if isinstance(node, ast.Call):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else None
        name = func.id if isinstance(func, ast.Name) else name
        if name == "_match_brace":
            return "calls _match_brace"
        if name in _SEARCHES and any(
            isinstance(a, ast.Constant)
            and isinstance(a.value, str)
            and a.value.strip() in _BRACES
            for a in node.args
        ):
            return "searches for a brace"
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "re"
            and node.args
            and _TO_BODY.search("".join(_strings(node.args[0])))
        ):
            return "matches a header up to its brace"
    return None


def uses(source: str) -> "list[tuple[str, str, int]]":
    """``(owner, how, line)`` for each part of a body finder in *source*.

    *owner* is the function it is in, or the name a module-level statement
    assigns.
    """
    out = []

    def walk(node: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = owner
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = child.name
            elif not owner and isinstance(child, ast.Assign):
                target = child.targets[0]
                name = getattr(target, "id", "")
            how = _how(child)
            if how:
                out.append((name, how, child.lineno))
            walk(child, name)

    walk(ast.parse(source), "")
    return out


def _sources() -> "list[Path]":
    """jm's own code: not its templates (a generated project's) nor the
    bundled examples."""
    return [
        p
        for p in sorted(_PKG.rglob("*.py"))
        if not {"templates", "examples"} & set(p.relative_to(_PKG).parts)
    ]


def _found() -> "dict[tuple[str, str], list[str]]":
    found: "dict[tuple[str, str], list[str]]" = {}
    for path in _sources():
        rel = path.relative_to(_PKG).as_posix()
        for owner, how, line in uses(path.read_text(encoding="utf-8")):
            found.setdefault((rel, owner), []).append(f"{line}: {how}")
    return found


def test_no_second_body_finder() -> None:
    offenders = [
        f"{rel} {owner}: {', '.join(hows)}"
        for (rel, owner), hows in _found().items()
        if owner not in FINDER.get(rel, ())
        and owner not in ALLOWED.get(rel, {})
    ]
    assert not offenders, (
        "find a function and its body with just_makeit._docsync._functions; "
        "if this reads something that is not a function, list it in ALLOWED "
        "with what it reads:\n" + "\n".join(offenders)
    )


def test_every_listed_use_is_still_there() -> None:
    found = _found()
    stale = [
        f"{rel} {owner}"
        for rel, owners in ALLOWED.items()
        for owner in owners
        if (rel, owner) not in found
    ]
    assert not stale, "remove from ALLOWED:\n" + "\n".join(stale)


def test_the_detector_reads_each_way_of_writing_one() -> None:
    def how(src: str) -> "list[str]":
        return [h for _, h, _ in uses(f"def f():\n    {src}\n")]

    assert how('if c == "{": pass') == ["compares a brace"]
    assert how('if c in "{;": pass') == ["compares a brace"]
    assert how('s.find("{", i)') == ["searches for a brace"]
    assert how("_match_brace(m, i)") == ["calls _match_brace"]
    for pattern in (
        r"\)\s*\{",
        r"\w+\([^)]*\)\s*\{(.*?)\}",
        r"\w+\s*\([^;{]*\)\s*\{",
        r"\)\s*([;{])",
    ):
        assert how(f're.search(r"{pattern}", s)') == [
            "matches a header up to its brace"
        ], pattern
    assert how('x = "${A}"') == []
    assert how('re.search(r"\\{[^}]*\\}", s)') == []


def test_the_scan_reaches_the_finder() -> None:
    """A scan of the wrong tree would pass by finding nothing."""
    found = _found()
    assert ("_docsync.py", "_functions") in found
    assert ("_docsync.py", "_match_brace") in found
