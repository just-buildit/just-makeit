"""
_impl.py — utilities for --impl and --replace.

--impl file::funcname  Extract the body of funcname from a C file and
                       inject it into the generated stub, replacing the
                       /* <<IMPLEMENT>> */ placeholder.

--impl file::N:M       Instead of a function body, lift lines N through M
                       (inclusive, 1-based) verbatim from the file. Useful
                       when the source you are lifting from isn't a single
                       named function (a macro block, a snippet, a loop).

--replace old::new     Apply a string replacement to the extracted body
                       before injection.  Repeatable; applied in order.

Both forms compose with the SLOT::file::ref lifecycle syntax
(e.g. create::ref.c::40:55) and with TOML `impl_file`.

Public API
----------
parse_impl(spec)           -> (Path, ref)   ref = funcname or "N:M"
parse_replace(spec)        -> (old, new)
extract_body(path, name)   -> str        (inner lines between { and })
extract_lines(path, n, m)  -> str        (lines n..m inclusive)
extract(path, ref)         -> str        (dispatch on funcname vs "N:M")
apply_replacements(text, [(old, new)])  -> str
load_impl(spec, replacements)           -> str  (full pipeline)
inject_body_into_stub(stub, body)       -> str  (last fn in stub)
patch_function_body(text, name, body)   -> str  (named fn in C text)
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


# ── parsing ───────────────────────────────────────────────────────────────────


_LINE_RANGE_RE = re.compile(r"^(\d+):(\d+)$")


def parse_impl(spec: str) -> tuple[Path, str]:
    """Parse 'file::ref' into (Path(file), ref).

    *ref* is either a function name or an ``N:M`` line range; the caller
    (``extract``) decides which.
    """
    if "::" not in spec:
        print(
            f"error: --impl must be 'file::funcname' or 'file::N:M', "
            f"got: {spec!r}\n"
            "Examples:\n"
            "  --impl ../c/src/resamp_core.c::dp_resamp_execute\n"
            "  --impl ../c/src/resamp_core.c::40:55",
            file=sys.stderr,
        )
        sys.exit(1)
    file_part, ref = spec.split("::", 1)
    if not ref:
        print(
            f"error: --impl funcname / line range is empty in: {spec!r}",
            file=sys.stderr,
        )
        sys.exit(1)
    return Path(file_part), ref


def parse_replace(spec: str) -> tuple[str, str]:
    """Parse 'old::new' into (old, new).  new may be empty."""
    if "::" not in spec:
        print(
            f"error: --replace must be 'old::new', got: {spec!r}\n"
            "Example: --replace dp_resamp_::resamp_",
            file=sys.stderr,
        )
        sys.exit(1)
    old, new = spec.split("::", 1)
    if not old:
        print(
            f"error: --replace 'old' is empty in: {spec!r}",
            file=sys.stderr,
        )
        sys.exit(1)
    return old, new


# ── extraction ────────────────────────────────────────────────────────────────


def extract_body(filepath: Path, func_name: str) -> str:
    """Extract the body of func_name from a C source file.

    Returns the inner content between the outer { and }, with indentation
    normalised to 4 spaces.  Errors and exits if the function is not found
    as a definition (braced body, not a declaration ending in ;).

    Both the definition and its closing brace are found on the code alone
    (`_docsync._structure`), so a name or a brace in a comment, a string, a
    char literal or a preprocessor line does not count (gh-3004). A function
    defined more than once, and a body the preprocessor splits so that no
    one closing brace is right, are refused (:func:`_function_braces`)
    rather than picked from or lifted short.

    Example::

        # Reference file contains:
        #   size_t dp_execute(dp_state_t *s, ...) {
        #       for (...) { ... }
        #       return n;
        #   }
        body = extract_body(Path("ref.c"), "dp_execute")
        # body == "    for (...) { ... }\\n    return n;"
    """
    try:
        text = filepath.read_text(encoding="utf-8")
    except FileNotFoundError:
        print(
            f"error: --impl file not found: {filepath}",
            file=sys.stderr,
        )
        sys.exit(1)

    span = _function_braces(
        text,
        func_name,
        str(filepath),
        "Lift it by line range instead: --impl file::N:M.",
    )
    if span is None:
        print(
            f"error: function '{func_name}' not found as a definition "
            f"in {filepath}",
            file=sys.stderr,
        )
        sys.exit(1)
    open_idx, close_idx = span
    if close_idx < 0:
        print(
            f"error: unmatched braces extracting '{func_name}' "
            f"from {filepath}",
            file=sys.stderr,
        )
        sys.exit(1)

    return _normalise_indent(text[open_idx + 1 : close_idx])


def _function_braces(
    text: str, func_name: str, where: str, hint: str
) -> "tuple[int, int] | None":
    """The braces of *func_name*'s one definition in *text*, as offsets.

    None when *text* does not define it; the second offset is -1 when
    nothing closes the first. The one lookup :func:`extract_body` and
    :func:`patch_function_body` share.

    Raises
    ------
    _report.Refusal
        When *text* defines it more than once, naming each definition's
        line and preprocessor branch: which one is compiled is the
        preprocessor's answer, so jm picks none (gh-3004). Also when the
        preprocessor splits the body (`_docsync._body_end`). Either way
        the message names *where* the text came from and ends in *hint*.
    """
    from . import _docsync, _report

    s = _docsync._structure(text)
    # ``(where it starts, its brace)`` per definition. A match starting
    # before the last one's body closes is not another: it is nested in that
    # body, or is a second signature over it.
    found: "list[tuple[int, int]]" = []
    past = -1
    for _, start, brace in _docsync._definitions(s.mask, re.escape(func_name)):
        if start >= past:
            found.append((start, brace))
            past = _docsync._match_brace(s.mask, brace)
    if not found:
        return None
    if len(found) > 1:
        each = ", ".join(
            f"line {text.count(chr(10), 0, start) + 1}"
            f" ({_docsync._branch_at(s, start)})"
            for start, _ in found
        )
        at = f" in {where}" if where else ""
        raise _report.Refusal(
            f"{func_name} is defined {len(found)} times{at}: {each}."
            f" jm does not pick one. {hint}"
        )
    open_idx = found[0][1]
    return open_idx, _docsync._body_end(
        s, open_idx, func_name, where=where, hint=hint
    )


def extract_lines(filepath: Path, start: int, end: int) -> str:
    """Lift lines *start*..*end* inclusive (1-based) from a source file.

    Indentation is normalised the same way ``extract_body`` normalises a
    function body, so the lifted block drops into a generated stub cleanly.
    Errors and exits on an out-of-bounds or inverted range.

    Example::

        # Reference file lines 40-42 are:
        #   40: for (size_t i = 0; i < n; i++)
        #   41:     out[i] = in[i] * g;
        #   42: return n;
        body = extract_lines(Path("ref.c"), 40, 42)
    """
    try:
        text = filepath.read_text(encoding="utf-8")
    except FileNotFoundError:
        print(
            f"error: --impl file not found: {filepath}",
            file=sys.stderr,
        )
        sys.exit(1)

    lines = text.split("\n")
    if start < 1 or end < start or end > len(lines):
        print(
            f"error: --impl line range {start}:{end} is out of bounds for "
            f"{filepath} (has {len(lines)} lines); expected 1 <= N <= M <= "
            f"{len(lines)}.",
            file=sys.stderr,
        )
        sys.exit(1)

    return _normalise_indent("\n".join(lines[start - 1 : end]))


def extract(filepath: Path, ref: str) -> str:
    """Lift a body by function name, or by ``N:M`` line range (inclusive).

    ``ref`` of the form ``<digits>:<digits>`` is a line range; anything
    else is treated as a function name. C identifiers can neither start
    with a digit nor contain ``:``, so the two forms never collide.
    """
    m = _LINE_RANGE_RE.match(ref)
    if m:
        return extract_lines(filepath, int(m.group(1)), int(m.group(2)))
    return extract_body(filepath, ref)


def _normalise_indent(inner: str) -> str:
    """Strip one level of leading indentation from extracted body lines."""
    lines = inner.split("\n")
    # Trim leading/trailing blank lines
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    # Minimum indent of the non-empty lines that start a line of their own;
    # a continued one is part of the line above and is left as written.
    continued = _continued(lines)
    min_indent = min(
        len(ln) - len(ln.lstrip())
        for ln, c in zip(lines, continued)
        if ln.strip() and not c
    )
    return "\n".join(
        ln[min_indent:] if not c and len(ln) >= min_indent else ln
        for ln, c in zip(lines, continued)
    )


def _continued(lines: "list[str]") -> "list[bool]":
    r"""Whether each of *lines* continues the one above it (gh-3004).

    A backslash ending a line splices the next one onto it, so leading
    space there is not indentation: inside a string literal it is part of
    the string. A literal cannot cross a line any other way
    (`_docsync._code_mask` reads it so), so this one test covers a literal,
    a macro and a ``//`` comment alike.

    >>> _continued(['puts("a\\', 'b");', "x();"])
    [False, True, False]
    """
    return [
        i > 0 and lines[i - 1].rstrip(" \t").endswith("\\")
        for i in range(len(lines))
    ]


# ── transformation ────────────────────────────────────────────────────────────


def apply_replacements(
    text: str,
    replacements: list[tuple[str, str]],
) -> str:
    """Apply each (old, new) pair in order.

    Uses word-boundary matching for simple alphanumeric identifiers
    (letters/digits only, no underscores) so that e.g.
    ``--replace n::w_len`` does not corrupt ``return`` or ``int``.

    Uses literal string replacement for patterns that contain underscores
    or non-word characters, e.g. ``--replace dp_kaiser::kaiser`` (prefix
    substitution), where word-boundary matching would prevent matching
    ``dp_kaiser_window`` because ``dp_kaiser`` is not a complete word.
    """
    for old, new in replacements:
        if re.match(r"^[A-Za-z][A-Za-z0-9]*$", old):
            text = re.sub(r"\b" + re.escape(old) + r"\b", new, text)
        else:
            text = text.replace(old, new)
    return text


def load_impl(
    impl_spec: str,
    replacements: list[tuple[str, str]],
) -> str:
    """Full pipeline: parse spec → extract body/lines → apply replacements."""
    filepath, ref = parse_impl(impl_spec)
    body = extract(filepath, ref)
    return apply_replacements(body, replacements)


# ── injection ─────────────────────────────────────────────────────────────────


def inject_body_into_stub(stub: str, impl_body: str) -> str:
    """Replace the LAST function body in stub with impl_body.

    The generated stubs always end with the 'main' implementation
    function (for variable-output stubs, that means the processing
    function, not _max_out, since _max_out comes first).

    Also removes the preceding /* <<IMPLEMENT: ... >> */ comment line
    when present, since the stub now has a real implementation.

    impl_body is indented 4 spaces per line; blank lines are preserved
    as empty lines.

    Returns stub unchanged if no function definition is found.
    """
    open_pos = stub.rfind("\n{\n")
    close_pos = stub.rfind("\n}")
    if open_pos == -1 or close_pos <= open_pos:
        return stub

    indented = _indent4(impl_body)

    # Remove the last /* <<IMPLEMENT: ... >> */ comment before this function.
    # The comment is always a single line ending with ' >> */\n'.
    impl_re = re.compile(r"/\* <<IMPLEMENT[^>]*>> \*/\n")
    last_marker: re.Match | None = None
    for m in impl_re.finditer(stub, 0, open_pos + 1):
        last_marker = m

    if last_marker is not None:
        # Keep: everything before comment + signature + new body
        sig = stub[last_marker.end() : open_pos]
        return stub[: last_marker.start()] + sig + "\n{\n" + indented + "\n}\n"

    # No comment found — just replace the body.
    return stub[: open_pos + 3] + indented + "\n}\n"


def patch_function_body(
    text: str,
    func_name: str,
    impl_body: str,
    where: str = "",
) -> str:
    """Replace the body of func_name in arbitrary C text with impl_body.

    Used to patch the step() body in an already-written _core.h.
    Returns text unchanged if func_name is not found as a definition, and
    refuses one it cannot patch whole (:func:`_function_braces`), naming
    *where* the text came from.
    """
    span = _function_braces(
        text,
        func_name,
        where,
        "Give it one definition, or remove `impl` and write the bodies"
        " there yourself.",
    )
    if span is None or span[1] < 0:
        return text
    open_idx, close_idx = span
    indented = _indent4(impl_body)
    return text[: open_idx + 1] + "\n" + indented + "\n" + text[close_idx:]


def _indent4(body: str) -> str:
    """Indent each line of body by 4 spaces; blank lines become empty."""
    lines = body.split("\n")
    if lines and not lines[-1]:
        lines.pop()
    return _indent_lines([line if line.strip() else "" for line in lines])


def _indent_lines(lines: "list[str]", indent: str = "    ") -> str:
    r"""*lines* of a C body joined, each non-blank one indented by *indent*.

    The one way an author's body is indented into jm's C. A line continuing
    the one above (:func:`_continued`) is written as it is: indenting it
    would change a string literal.

    >>> print(_indent_lines(['puts("a\\', 'b");']))
        puts("a\
    b");
    """
    return "\n".join(
        indent + line if line.strip() and not c else line
        for line, c in zip(lines, _continued(lines))
    )
