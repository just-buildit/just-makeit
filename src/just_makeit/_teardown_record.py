"""jm's record of the teardown bodies it wrote: the only proof of authorship.

gh-3014. A module object's ``destroy``, ``__exit__`` and ``tp_dealloc`` are
where an author may write a statement or a comment, so jm replaces one only
when it can PROVE the whole body is its own. A fixed list of renders cannot
prove that after the manifest changes (an error, a message, ``fn``, ``exit``,
``wake``, ``returns``: no list covers the old values), so jm records a digest
of the exact body it last wrote or confirmed, and replaces a body only when
its digest equals the exact text being replaced.

The record is **only a digest**. It lives in the manifest
(``[module.X] applied_teardown``, `_config.record_teardown`), which anyone may
edit, merge or copy from another project, so nothing about it is trusted but
the hash: an entry claims exactly the text whose digest it holds, in the class
and function it names, and no other. A value that is not a well-formed entry
is refused when the manifest loads, never read.

What is hashed is the exact span jm replaces: from the first token of the
function's definition to its closing ``}``, as `_ctext` reads it. Every token
and comment as spelled, directives with their text; only the layout between
tokens is ignored (so the project's formatter re-wrapping a line does not
change it, and a re-wrapped comment or string does). The digest is taken from
the text AFTER jm's formatter has run, from the new body's own position, never
from an unformatted render.

This module is pure: it reads and writes no file and calls no command.
`_config.record_teardown` is its one writer, and nothing calls that yet -- the
record exists, is read and is validated, and no command uses it.

Examples
--------
>>> body = "static PyObject *\\nS_destroy(S *self)\\n{\\n    return NULL;\\n}"
>>> d = digest(body)
>>> d.startswith("sha256:") and len(d) == 71
True
>>> rec = remember({}, "src", "destroy", body)
>>> matches(rec, "src", "destroy", body.replace("    ", "\\t"))
True
>>> matches(rec, "src", "destroy", body.replace("NULL", "NULL; /* mine */"))
False
>>> dump(rec) == [f"src.destroy={d}"]
True
"""

from __future__ import annotations

import hashlib
import re

from . import _ctext

__all__ = [
    "FUNCTIONS",
    "MalformedRecord",
    "digest",
    "parse",
    "dump",
    "matches",
    "remember",
    "keep_or_clear",
    "forget",
]

#: The teardown functions, by the name a record and a ``teardown_accepted``
#: row use: ``destroy``, ``__exit__`` and ``tp_dealloc``.
FUNCTIONS = ("destroy", "exit", "dealloc")

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
#: A fragment id: a component's name, or a view's lowercased class name.
_FRAG_RE = re.compile(r"[a-z0-9_]+")
_ENTRY_RE = re.compile(r"([a-z0-9_]+)\.([a-z]+)=(sha256:[0-9a-f]{64})")


class MalformedRecord(Exception):
    """A record value that is not a well-formed list of entries."""

    def __init__(self, problems: "list[str]"):
        super().__init__("; ".join(problems))
        self.problems = problems


def digest(text: str) -> str:
    """The digest of *text*: a function's exact span, as spelled.

    Raises `_ctext.Unreadable` when the text cannot be read exactly: a body
    jm cannot read is never recorded, so it is never proved to be its own.

    >>> digest("f(a,b);") == digest("f( a ,\\n b ) ;")
    True
    >>> digest('f("ab");') == digest('f("a" "b");')
    False
    >>> digest("a++b") == digest("a+ +b")
    False
    >>> digest("f(); /* x */") == digest("f(); /* x */\\n")
    True
    """
    lx = _ctext.lex_strict(text)
    canon = "\x1e".join(
        f"{kind}\x1f{spelling}" for kind, spelling in _ctext.spelled(lx)
    )
    return (
        "sha256:"
        + hashlib.sha256(canon.encode("utf-8", "surrogateescape")).hexdigest()
    )


def parse(entries: object) -> "dict[tuple[str, str], str]":
    """``{(fragment, function): digest}`` from a record's list of entries.

    An entry is ``"<fragment>.<function>=sha256:<64 hex>"``. Anything else is
    refused, all problems at once: a value that is not a list of strings, an
    entry that does not have that shape, a function that is not one of
    `FUNCTIONS`, and the same class and function twice.

    >>> zero = "sha256:" + "0" * 64
    >>> parse([f"src.destroy={zero}"]) == {("src", "destroy"): zero}
    True
    >>> try:
    ...     parse([f"src.close={zero}", "junk", f"a.exit={zero}", f"a.exit={zero}"])
    ... except MalformedRecord as e:
    ...     print(len(e.problems))
    3
    """
    if not isinstance(entries, list):
        raise MalformedRecord(
            [f"applied_teardown must be a list of strings, not {entries!r}"]
        )
    out: "dict[tuple[str, str], str]" = {}
    problems: "list[str]" = []
    for e in entries:
        shown = repr(e) if len(repr(e)) < 70 else repr(e)[:66] + "..."
        m = _ENTRY_RE.fullmatch(e) if isinstance(e, str) else None
        if m is None:
            problems.append(
                f"{shown}: not <fragment>.<function>=sha256:<64 hex digits>"
            )
            continue
        frag, fn, dig = m.groups()
        if fn not in FUNCTIONS:
            problems.append(
                f"{shown}: the function is not one of {', '.join(FUNCTIONS)}"
            )
        elif (frag, fn) in out:
            problems.append(f"{shown}: {frag}.{fn} is recorded twice")
        else:
            out[(frag, fn)] = dig
    if problems:
        raise MalformedRecord(problems)
    return out


def dump(record: "dict[tuple[str, str], str]") -> "list[str]":
    """The entries of *record*, sorted: the value the manifest holds.

    >>> dump({("b", "exit"): "sha256:" + "1" * 64, ("a", "destroy"): "sha256:" + "2" * 64})[0][:10]
    'a.destroy='
    """
    return sorted(f"{frag}.{fn}={dig}" for (frag, fn), dig in record.items())


def matches(
    record: "dict[tuple[str, str], str]", frag: str, fn: str, text: str
) -> bool:
    """Whether *record* proves *text* is jm's own *fn* of class *frag*.

    True only when the recorded digest of exactly that class and function
    equals *text*'s. Text that cannot be read exactly is never proved.

    >>> rec = remember({}, "a", "destroy", "f();")
    >>> matches(rec, "a", "destroy", "f();"), matches(rec, "b", "destroy", "f();")
    (True, False)
    >>> matches(rec, "a", "exit", "f();"), matches(rec, "a", "destroy", "g();")
    (False, False)
    >>> matches(rec, "a", "destroy", '"unterminated')
    False
    """
    want = record.get((frag, fn))
    if want is None:
        return False
    try:
        return digest(text) == want
    except _ctext.Unreadable:
        return False


def remember(
    record: "dict[tuple[str, str], str]", frag: str, fn: str, text: str
) -> "dict[tuple[str, str], str]":
    """*record* with *text* as the body jm wrote for *fn* of *frag*.

    For a body jm just wrote, taken from the text after its formatter ran.
    It replaces any digest recorded for that class and function.
    """
    _check_names(frag, fn)
    return {**record, (frag, fn): digest(text)}


def keep_or_clear(
    record: "dict[tuple[str, str], str]", frag: str, fn: str, text: str
) -> "dict[tuple[str, str], str]":
    """*record* after a command that did NOT write *fn* of *frag*.

    The entry stays while *text* still matches it, even when the body is out
    of date or could not be updated yet: it is the only proof jm wrote it, and
    a later command must still be able to show it. It is cleared when the body
    no longer matches (an author edited it), and only then.

    >>> rec = remember({}, "a", "destroy", "f();")
    >>> keep_or_clear(rec, "a", "destroy", "f();") == rec
    True
    >>> keep_or_clear(rec, "a", "destroy", "f(); /* mine */")
    {}
    """
    if (frag, fn) not in record or matches(record, frag, fn, text):
        return record
    return {k: v for k, v in record.items() if k != (frag, fn)}


def forget(
    record: "dict[tuple[str, str], str]",
    frag: str,
    fn: "str | None" = None,
) -> "dict[tuple[str, str], str]":
    """*record* without a class (all its functions) or one function of it.

    For a class or function that is gone. A record never moves to another
    class: a renamed class's entries are forgotten, not carried.

    >>> r = remember(remember({}, "a", "destroy", "f();"), "a", "exit", "g();")
    >>> sorted(forget(r, "a", "exit")), forget(r, "a")
    ([('a', 'destroy')], {})
    """
    return {
        k: v
        for k, v in record.items()
        if not (k[0] == frag and (fn is None or k[1] == fn))
    }


def _check_names(frag: str, fn: str) -> None:
    if not _FRAG_RE.fullmatch(frag) or fn not in FUNCTIONS:
        raise MalformedRecord(
            [
                f"cannot record {frag!r}.{fn!r}: a fragment id and one of "
                f"{', '.join(FUNCTIONS)}"
            ]
        )
