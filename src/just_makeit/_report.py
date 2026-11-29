"""One place that decides how heavily a warning reads.

Every warning jm prints during `jm apply` looked identical: same `warning:`
prefix, same weight, in the order the work happened to reach them. Most are
advisory — `apply` is about to fix the thing, or the difference is one only
the author can settle and no command will clear. A couple are not: they are
the same conditions `jm status --check` fails on, so leaving them unactioned
means CI goes red, or worse, that a published artifact is wrong.

That distinction was invisible, and its absence has a measured cost. doppler
shipped a constructor that raised when called as documented for months. The
warning naming that file and that reordering was correct and printed on every
single apply — inside a block of a dozen warnings about fragments that were
fine. Nobody was careless; the signal simply had no more weight than its
neighbours.

`jm status` gained the distinction in gh-823 (`!` gates, `~` does not). This
carries the same idea to `apply`'s stderr, where the finding is actually
*actionable* — `apply` is the command that can fix it — and adds the count as
a trailer, because "3 of the warnings above fail the gate" is what survives a
long scroll when individual lines do not.

Deliberately not a severity *system*. Two weights, one question: will
`jm status --check` fail on this? Anything finer would need a policy nobody
has asked for, and a third level is how the second stops meaning anything.

Above both weights sits a refusal (gh-1777): jm declines to go on, and says
why. :class:`Refusal` marks one, and the CLI boundary (`_cli.main`) prints it
as one ``error:`` line and exits 1, without the stack frames that make an
author's own mistake read as a crash in jm. It is a ``ValueError`` so every
existing ``except ValueError`` still catches it; the boundary catches only the
subclass, so a ``ValueError`` jm did not raise on purpose -- a bug -- still
tracebacks.
"""

from __future__ import annotations

import sys

from ._perprocess import per_process


class Refusal(ValueError):
    """jm declines a manifest or a command, with a message for its author.

    Raise this, not a bare ``ValueError``, wherever jm refuses on purpose.
    The message is the whole report: it names the file or key, what is wrong
    and what to do, because the CLI prints it alone as
    ``error: <message>`` and exits 1. Set ``JM_DEBUG=1`` to get the traceback
    back.

    Public as ``just_makeit.Refusal`` (gh-2452): this class, re-exported,
    so a script calling ``just_makeit.load_manifest`` can catch a refused
    manifest by name and read every problem from ``.errors``.

    Parameters
    ----------
    message : str
        The whole report.
    errors : iterable of str, optional
        The problems, one per line of :meth:`report`; default: *message*.

    Notes
    -----
    A refusal may name several problems at once (gh-2440): *errors* holds
    them, one per ``error:`` line, and the message is their join. Without
    *errors* the one message is the one error. :meth:`report` is how every
    printer renders it, so each problem reads ``error: ...`` on its own line.

    ``tests/test_gh1777_refusal_ratchet.py`` holds the count of bare
    ``raise ValueError`` sites per file, and it may only shrink: a new
    deliberate refusal uses this type.

    Examples
    --------
    >>> issubclass(Refusal, ValueError)
    True
    >>> str(Refusal("objects/gen.toml: 'gen' already exists."))
    "objects/gen.toml: 'gen' already exists."
    >>> print(Refusal("one").report())
    error: one
    >>> r = Refusal.of(["a: bad", "b: worse"])
    >>> r.errors
    ('a: bad', 'b: worse')
    >>> print(r.report())
    error: a: bad
    error: b: worse

    A manifest ``just_makeit.load_manifest`` refuses, caught by the
    public name:

    >>> import pathlib, shutil, tempfile
    >>> import just_makeit
    >>> root = pathlib.Path(tempfile.mkdtemp())
    >>> _ = (root / "just-makeit.toml").write_text(
    ...     '[project]\\nname = "demo"\\nversion = "0.1.0"\\n'
    ...     '[module.a]\\nobjects = []\\nplatforms = ["plan9"]\\n'
    ...     '[module.b]\\nobjects = []\\nplatforms = ["plan9"]\\n'
    ... )
    >>> try:
    ...     just_makeit.load_manifest(root)
    ... except just_makeit.Refusal as exc:
    ...     print(len(exc.errors), all("plan9" in e for e in exc.errors))
    2 True
    >>> shutil.rmtree(root)
    """

    def __init__(self, message, errors=None) -> None:
        super().__init__(message)
        self.errors = tuple(errors) if errors else (str(message),)

    @classmethod
    def of(cls, errors) -> "Refusal":
        """A refusal naming each of *errors*, duplicates dropped, in order."""
        unique = tuple(dict.fromkeys(errors))
        return cls("\n".join(unique), unique)

    def report(self) -> str:
        """Each error as an ``error: <text>`` line, as the CLI prints it."""
        return "\n".join(f"error: {e}" for e in self.errors)


def error_report(exc: BaseException) -> str:
    """*exc* as the ``error:`` lines a command prints before exiting 1.

    A :class:`Refusal` renders every error it carries on its own line; any
    other exception -- a ``ValueError`` some handler also catches -- is one
    ``error: <message>`` line, as before.

    Examples
    --------
    >>> print(error_report(ValueError("bad")))
    error: bad
    >>> print(error_report(Refusal.of(["x", "y", "x"])))
    error: x
    error: y
    """
    if isinstance(exc, Refusal):
        return exc.report()
    return f"error: {exc}"


#: Every `jm status` finding that adds to the count `--check` fails on, by
#: the heading it prints under, and whether `status_allow` (or ``--allow``)
#: can exempt one. A heading absent from here is advisory.
#:
#: gh-1922: every sentence about gating is read from this -- the footers and
#: ``(!)`` marks `status` prints, the weight of an `apply` warning, and
#: (held by test) the docs table and the CLI help. ``_status.run`` asserts
#: its counts are keyed by exactly these.
GATES: "dict[str, bool]" = {
    "MISSING": True,
    "STALE": True,
    "SUPERSEDED": True,
    "DROPPED": False,
    "DRIFT": False,
    "VERSION": True,
    "BACKEND": True,
    "DOC": True,
    "ORPHAN": True,
    "DECLINED": True,
    "KWARGS": True,
    "RECORDS": True,
    "PROPERTY STATUS": True,
    "DIAGNOSTICS": True,
    # Counts only while `strict_examples` / ``--strict-examples`` is on.
    "STRICT EXAMPLES": False,
    "UNBUILT": True,
    "UNRUN": True,
    "UNPARSEABLE": False,
    "UNANCHORED": True,
    "UNWIRED": True,
    "DANGLING": False,
    "UNEXPLAINED OPT-OUT": False,
    "CTOR": False,
    "ORDER": False,
    # gh-2942: a tree `apply` warns does not build, and leaves as it is.
    "UNDEFINED": False,
    "FAMILY": False,
    # gh-2941: an enum renumbered against jm's record of what it applied.
    # The route is `jm apply --renumber`, not an exemption.
    "RENUMBER": False,
    "WHY": False,
    "GUARD": False,
    "CHANGED WHILE STATUS RAN": True,
}


def verdict(heading: str, *, counted: bool = True) -> str:
    """The sentence saying whether a finding under *heading* is drift.

    Parameters
    ----------
    heading : str
        The heading `jm status` prints the finding under. One absent from
        :data:`GATES` is advisory.
    counted : bool
        False for a finding whose heading gates only sometimes, where this
        one does not: an over-width example without `strict_examples`, a
        rename left to `upgrade`.

    Examples
    --------
    >>> verdict("KWARGS")
    'Counted as drift: `--check` fails unless `status_allow` exempts it.'
    >>> verdict("CTOR")
    'Counted as drift: `--check` fails, and `status_allow` cannot exempt it.'
    >>> verdict("OUTDATED")
    'Not drift: `--check` does not fail on it.'
    >>> verdict("STRICT EXAMPLES", counted=False)
    'Not drift: `--check` does not fail on it.'
    """
    if not counted or heading not in GATES:
        return "Not drift: `--check` does not fail on it."
    if GATES[heading]:
        return (
            "Counted as drift: `--check` fails unless `status_allow` exempts"
            " it."
        )
    return (
        "Counted as drift: `--check` fails, and `status_allow` cannot exempt"
        " it."
    )


def gates_on(heading: str, *, allowed: bool = False) -> bool:
    """Whether `jm status --check` fails on a finding under *heading*.

    What an `apply` warning passes as ``gates``. *heading* must be one of
    :data:`GATES`: a warning that claims to gate names the row it gates
    through, so a condition with no row cannot be marked ``!``.

    Parameters
    ----------
    heading : str
        A key of :data:`GATES`; any other raises ``KeyError``.
    allowed : bool
        Whether `status_allow` names this finding.

    Examples
    --------
    >>> gates_on("VERSION"), gates_on("VERSION", allowed=True)
    (True, False)
    >>> gates_on("CTOR", allowed=True)
    True
    """
    exemptible = GATES[heading]
    return not (allowed and exemptible)


def mark(heading: str) -> str:
    """The summary line's ``(!)``, for a heading that gates.

    Examples
    --------
    >>> mark("KWARGS"), mark("OUTDATED")
    (' (!)', '')
    """
    return f" ({_GATE_MARK})" if heading in GATES else ""


def bullet(heading: str) -> str:
    """The mark before an entry listed under *heading*: ``!`` gates.

    Examples
    --------
    >>> bullet("KWARGS"), bullet("UNRECONCILED")
    ('!', '~')
    """
    return _GATE_MARK if heading in GATES else _ADVISORY_MARK


def allowed_note(heading: str) -> str:
    """The tag beside an entry `status_allow` has exempted.

    A heading nothing can exempt must never print it, so one raises.

    Examples
    --------
    >>> allowed_note("KWARGS")
    '(allowed by status_allow — not counted)'
    >>> allowed_note("CTOR")
    Traceback (most recent call last):
        ...
    AssertionError: CTOR cannot be allowed
    """
    assert GATES[heading], f"{heading} cannot be allowed"
    return "(allowed by status_allow — not counted)"


#: Marks a warning whose condition `jm status --check` counts as drift. The
#: same characters `jm status` uses in its own listings, so a reader who has
#: seen one recognises the other.
_GATE_MARK = "!"
_ADVISORY_MARK = "~"

#: Gating warnings emitted since the last :func:`reset`. Module state because
#: the emitters are scattered across `_docsync`, `_apply` and `_object`, and
#: threading a counter through every one of them would be a worse trade than
#: a counter in a single-command process.
_gating = 0


#: The console scripts that run `_cli.main` (``[project.scripts]``).
_JM_SCRIPTS = frozenset({"jm", "just-makeit"})


def running_verb(argv: "list[str] | None" = None) -> str:
    """The command this process runs, spelled as a message names it.

    gh-2114. A check that several verbs share -- `_object`'s module
    CMakeLists ask, reached from ``jm object``, ``jm method``, ``jm
    remove`` and the rest -- refuses in the name of the command the author
    typed, not a generic "this command" that leaves them to work out which.
    That command is ``argv[1]`` when *argv* (default ``sys.argv``) is jm's
    own console script; the in-process runner (`_example.run_cli`) sets it
    the same way.

    Anywhere else -- a test calling a writer directly, under pytest's argv
    -- there is no command to name, and the answer says only that.

    Examples
    --------
    >>> running_verb(["/venv/bin/jm", "object", "x", "--module", "m"])
    '`jm object`'
    >>> running_verb(["just-makeit", "remove", "object", "w"])
    '`jm remove`'
    >>> running_verb(["/venv/bin/pytest", "tests/test_x.py"])
    'this command'
    >>> running_verb(["jm", "--help"])
    'this command'
    """
    from pathlib import Path

    argv = sys.argv if argv is None else argv
    if (
        len(argv) > 1
        and Path(argv[0]).stem in _JM_SCRIPTS
        and not argv[1].startswith("-")
    ):
        return f"`jm {argv[1]}`"
    return "this command"


def reset() -> None:
    """Zero the gating count. Called at the start of a command that reports."""
    global _gating
    _gating = 0


def gating_count() -> int:
    """How many gating warnings have been emitted since :func:`reset`."""
    return _gating


#: Every warning text :func:`warn` has printed with ``once=True`` in this
#: process. One set for every advisory that deduplicates (gh-2244): three
#: modules each kept their own, and the in-process runner, which must empty
#: them between commands, knew about none of them.
_SAID: "set[str]" = per_process(set())


def warn(
    text: str,
    *,
    gates: bool = False,
    stream=None,
    indent: str = "",
    once: bool = False,
) -> bool:
    """Print one warning, weighted.

    Parameters
    ----------
    text : str
        The message, without a ``warning:`` prefix — this owns the prefix so
        the two weights cannot drift into being spelled differently.
    gates : bool
        True when `jm status --check` counts this condition as drift. The
        honest test is whether the condition reaches `drift_count`, not
        whether it feels important: a warning marked as gating that does not
        fail the gate teaches the reader to ignore the mark, which is the
        failure this exists to remove.
    stream : file-like, optional
        Defaults to stderr. One caller reports on stdout, inside `apply`'s
        own output block, and stays there — the mark is the point, and
        silently moving a line between streams would break anyone parsing
        either.
    indent : str
        Leading whitespace, for a warning nested in a report block.
    once : bool
        Print *text* at most once per process. For a check that runs on
        every manifest load: ``jm apply`` loads the real tree and its temp
        scaffold, and a reader should hear each thing once. The memory is
        `_perprocess` state, so the in-process runner empties it before
        each command, as a new process would (gh-2244).

    Returns
    -------
    bool
        True when the warning was printed; False only when *once* held it
        back.

    Examples
    --------
    >>> import io
    >>> out = io.StringIO()
    >>> warn("said once", once=True, stream=out)
    True
    >>> warn("said once", once=True, stream=out)
    False
    >>> print(out.getvalue(), end="")
    warning ~: said once
    """
    global _gating
    if once:
        if text in _SAID:
            return False
        _SAID.add(text)
    if gates:
        _gating += 1
    mark = _GATE_MARK if gates else _ADVISORY_MARK
    print(f"{indent}warning {mark}: {text}", file=stream or sys.stderr)
    return True


def trailer(stream=None) -> None:
    """Summarise the gating warnings, if any. Emits nothing when there are
    none, so a clean run gains no noise."""
    if not _gating:
        return
    n = _gating
    print(
        f"\n{n} of the warning(s) above fail `jm status --check` "
        f"(marked `{_GATE_MARK}`). The rest are advisory.",
        file=stream or sys.stderr,
    )
