"""The root `CMakeLists.txt` fixes a project is missing (gh-1459, gh-1471).

The root `CMakeLists.txt` is :data:`just_makeit._createonly.PARTIAL`: `apply`
splices its marked blocks (components, modules, external dependencies) and
never touches anything else, because the rest is where an author's own
targets live (gh-959). So every fix jm makes to the root template *outside*
those blocks reaches a new project and never an existing one -- and `status`,
which cannot diff a partial file whole without calling the author's own work
drift, said nothing. gh-1452's libm link and gh-1368's Windows defaults were
both lost that way: an upgraded project that `status --check` called clean
did not link through `find_package`, and did not build under clang-cl at all.

The user settled the ownership question (2026-09-23): the file stays the
author's, `apply` writes nothing new into it, and `status` names each missing
fix **specifically**. Not a whole-file diff -- that is gh-959's noise -- but
one line per fix the template carries and the project's file does not, each
saying what breaks without it. `jm status --diff` prints the difference from
today's render beside it, so the text to merge from is one command away.

:data:`FIXES` is the table. Each row asks whether the author's file *does the
thing*, not whether it contains jm's text: the file is read as a sequence of
CMake command invocations (:func:`calls`) with comments removed, so a
formatter reflowing arguments across lines, re-indenting, or rewrapping a
comment changes nothing a row reads -- the formatter-is-the-adversary lesson,
learned on gh-1452's own anchor. And a row accepts the equivalent spellings a
CMake author would reach for (``CMAKE_WINDOWS_EXPORT_ALL_SYMBOLS`` as well as
the target property, ``-D_USE_MATH_DEFINES`` as well as the bare define), so a
project that fixed a problem its own way is not told it did not.

A row that cannot apply -- the static library's name, where the project
declares no static library -- is skipped rather than reported, so a project
that removed jm's combined library is not told to fix one it does not have.

GATE: `tests/test_gh1459_root_cmake_findings.py` renders a fresh project and
requires zero findings (in cmake-format's other layouts too), then removes each
row's feature from that file and requires exactly that row to fire.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, NamedTuple, Optional
from . import _links as LK


class Call(NamedTuple):
    """One CMake command invocation: lower-cased name and its argument words.

    Quotes are removed from quoted arguments, and parentheses inside an
    argument list (an ``if()`` condition's grouping) are dropped: no row
    asks about either.
    """

    name: str
    args: "tuple[str, ...]"


_OPEN_BRACKET = re.compile(r"\[(=*)\[")
_COMMAND = re.compile(r"(?<![\w$<{:])([A-Za-z_][A-Za-z0-9_]*)[ \t]*\(")
_WORD = re.compile(r'\[(=*)\[.*?\]\1\]|"(?:[^"\\]|\\.)*"|[^\s()"]+', re.S)


def _literal_end(s: str, i: int) -> Optional[int]:
    """The index just past a quoted or bracket argument starting at *i*.

    ``None`` when neither starts there. gh-1604: this is the ONE answer to
    "where does this literal end", asked by :func:`_strip_comments` and by
    :func:`calls`' parenthesis matching alike. Both kinds may span lines, so
    the question is asked of the whole text, never a line at a time -- the
    per-line reset is what took a ``#`` inside either for a comment and
    dropped the rest of that line, so a template change there compared
    equal and ``apply`` never delivered it. An unterminated literal runs to
    the end of the text, as CMake would reject it anyway.

    >>> _literal_end('"a # b" x', 0)
    7
    >>> _literal_end('[==[ ]] ]==] x', 0)
    12
    >>> _literal_end('[x]', 0) is None
    True
    """
    if s.startswith('"', i):
        j = i + 1
        while j < len(s) and s[j] != '"':
            j += 2 if s[j] == "\\" else 1
        return min(j + 1, len(s))
    m = _OPEN_BRACKET.match(s, i)
    if not m:
        return None
    close = "]" + m.group(1) + "]"
    end = s.find(close, m.end())
    return len(s) if end < 0 else end + len(close)


def _strip_comments(text: str, keep_offsets: bool = False) -> str:
    """Drop line and bracket ``#`` comments, keeping any ``#`` inside a
    quoted or bracket argument (gh-1604).

    *keep_offsets* blanks each comment instead, every character but a
    newline becoming a space, so an index into the result is one into
    *text* (gh-2429: :func:`call_spans` edits the original at it).

    >>> _strip_comments('a("x # y") # z')
    'a("x # y") '
    >>> _strip_comments('a([[\\n# kept\\n]]) #[[ gone\\n]] b')
    'a([[\\n# kept\\n]])   b'
    >>> _strip_comments('a() # z\\nb()', keep_offsets=True)
    'a()    \\nb()'
    """

    def _blank(chunk: str) -> str:
        return re.sub(r"[^\n]", " ", chunk)

    out = []
    i = 0
    while i < len(text):
        end = _literal_end(text, i)
        if end is not None:
            out.append(text[i:end])
            i = end
            continue
        if text[i] == "#":
            end = _literal_end(text, i + 1)
            if end is not None and text.startswith("[", i + 1):
                out.append(_blank(text[i:end]) if keep_offsets else " ")
                i = end
                continue
            nl = text.find("\n", i)
            nl = len(text) if nl < 0 else nl
            if keep_offsets:
                out.append(" " * (nl - i))
            i = nl
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _unwrap(word: str) -> str:
    """A word's value: a quoted or bracket argument without its delimiters."""
    if word.startswith('"'):
        return word[1:-1]
    m = _OPEN_BRACKET.match(word)
    if m:
        return word[m.end() : -m.end()]
    return word


def calls(text: str) -> "list[Call]":
    """Every command invocation in *text*, in file order.

    Comments are removed first, then each ``name(`` is matched to its closing
    parenthesis by depth, skipping quoted and bracket arguments (a
    parenthesis inside either is text, not grouping), so an invocation
    spread over any number of lines is one :class:`Call` -- which is what
    makes the rows below indifferent to how a formatter wraps it. A bracket
    argument is one word, so a change anywhere inside ``install(CODE [[ ...
    ]])`` is a change to that call (gh-1604).
    """
    return [c for c, _start, _end in call_spans(text)]


def call_spans(text: str) -> "list[tuple[Call, int, int]]":
    """:func:`calls`, each with where it sits in *text*: the index of its
    name and the index just past its closing parenthesis.

    gh-2429: the one parse for a reader that must also EDIT the file -- the
    native layout's respell adds an include line after a hand-written
    target's declaration. Comments are blanked rather than dropped, so the
    offsets are *text*'s own.

    >>> [(c.name, s, e) for c, s, e in call_spans("a(x) # c(y)\\nb(z)")]
    [('a', 0, 4), ('b', 12, 16)]
    """
    s = _strip_comments(text, keep_offsets=True)
    found: "list[tuple[Call, int, int]]" = []
    pos = 0
    while True:
        m = _COMMAND.search(s, pos)
        if not m:
            return found
        j, depth = m.end(), 1
        while j < len(s) and depth:
            end = _literal_end(s, j)
            if end is not None:
                j = end
                continue
            depth += {"(": 1, ")": -1}.get(s[j], 0)
            j += 1
        words = tuple(
            _unwrap(w.group(0)) for w in _WORD.finditer(s[m.end() : j - 1])
        )
        found.append((Call(m.group(1).lower(), words), m.start(), j))
        pos = j


class Root(NamedTuple):
    """The parsed root file, and the combined library targets it declares.

    ``shared``/``static`` are read back out of the file (an ``add_library``
    naming ``SHARED``/``STATIC`` whose name ends ``_lib``/``_lib_static``)
    rather than assumed from the manifest, on
    :func:`just_makeit._libwiring.lib_targets`'s reasoning: a project
    scaffolded before the combined library existed, or that removed it, has
    none, and a row about that library then has nothing to ask.
    """

    calls: "tuple[Call, ...]"
    shared: Optional[str]
    static: Optional[str]
    #: gh-1589: the file carries jm's managed install block (both sentinel
    #: lines, once each, in order). Read from the raw text, because the
    #: sentinels are comments and :attr:`calls` has none.
    managed_install: bool = False

    def words(self) -> "set[str]":
        return {w for c in self.calls for w in c.args}


#: gh-1589: the managed install block runs from the line after the begin
#: sentinel to the end sentinel. The begin line is the ``# ── Install`` header
#: every jm scaffold has carried, so an older project already has one of the
#: two; the end line is what makes the section jm's.
INSTALL_BEGIN = re.compile(r"^# ── Install\b.*$", re.M)
INSTALL_END = re.compile(r"^# ── End install\b.*$", re.M)


def install_block(text: str) -> "Optional[tuple[int, int]]":
    """The span of the managed install block's CONTENT in *text*.

    From the start of the line after the begin sentinel to the start of the
    end sentinel's line, or ``None`` when the file does not carry each
    sentinel exactly once, begin first -- a file `apply` must then leave
    alone, and `status` reports.

    >>> t = "a\\n# ── Install ──\\nx()\\n# ── End install ──\\nb\\n"
    >>> s, e = install_block(t)
    >>> t[s:e]
    'x()\\n'
    >>> install_block("# ── Install ──\\nx()\\n") is None
    True
    """
    b = list(INSTALL_BEGIN.finditer(text))
    e = list(INSTALL_END.finditer(text))
    if len(b) != 1 or len(e) != 1 or e[0].start() < b[0].end():
        return None
    return b[0].end() + 1, e[0].start()


def parse(text: str) -> Root:
    cs = tuple(calls(text))
    shared = static = None
    for c in cs:
        if c.name != "add_library" or len(c.args) < 2:
            continue
        if c.args[1] == "SHARED" and c.args[0].endswith("_lib"):
            shared = shared or c.args[0]
        if c.args[1] == "STATIC" and c.args[0].endswith("_lib_static"):
            static = static or c.args[0]
    return Root(cs, shared, static, install_block(text) is not None)


_TRUE = {"ON", "TRUE", "YES", "Y", "1"}


def _after(args: "tuple[str, ...]", key: str) -> Optional[str]:
    """The word following *key* in *args*, or None."""
    for i, w in enumerate(args[:-1]):
        if w == key:
            return args[i + 1]
    return None


def _has_libm(r: Root) -> bool:
    # The combined library links libm PUBLICly. `-lm` or a bare `m` links it
    # outright; `${JM_MATH_LIBRARY}` does only when something defines it --
    # a reference to an undeclared variable expands to nothing and links no
    # libm at all, which is gh-1305's quieter failure.
    defined = any(
        c.name in ("find_library", "set")
        and c.args[:1] == ("JM_MATH_LIBRARY",)
        for c in r.calls
    )
    targets = {r.shared, r.static}
    for c in r.calls:
        if c.name != "target_link_libraries" or not c.args:
            continue
        if c.args[0] not in targets and not c.args[0].startswith("${"):
            continue
        for w in c.args[1:]:
            if w in ("m", "-lm") or "-lm>" in w:
                return True
            if "JM_MATH_LIBRARY" in w and defined:
                return True
    return False


def _has_static_name(r: Root) -> bool:
    # A property call naming the static library and NOT the shared one, that
    # gives it an OUTPUT_NAME other than its stem's: the shared library's
    # import library is then no longer the same file. gh-1600: jm's managed
    # install block sets it once for every library a project installs, as
    # `${_jm_lib}_lib_static` -- a loop variable, read the way `libm` reads
    # `${lib_target}`, whose stem is `${_jm_lib}`.
    for c in r.calls:
        if c.name not in ("set_target_properties", "set_property"):
            continue
        static = [
            a
            for a in c.args
            if a == r.static
            or (a.startswith("${") and a.endswith("_lib_static"))
        ]
        if not static or r.shared in c.args:
            continue
        name = _after(c.args, "OUTPUT_NAME")
        if name and name != static[0][: -len("_lib_static")]:
            return True
    return False


def _has_export_all(r: Root) -> bool:
    return any(
        _after(c.args, key) in _TRUE
        for c in r.calls
        for key in (
            "WINDOWS_EXPORT_ALL_SYMBOLS",
            "CMAKE_WINDOWS_EXPORT_ALL_SYMBOLS",
        )
    )


def _has_default_build_type(r: Root) -> bool:
    # Decided BEFORE project(): that is where CMake fills in its own default,
    # which is Debug for clang-cl.
    for c in r.calls:
        if c.name == "project":
            return False
        if c.name == "set" and c.args[:1] == ("CMAKE_BUILD_TYPE",):
            return True
    return False


def _has_msvc_runtime(r: Root) -> bool:
    return any(
        (c.name == "set" and c.args[:1] == ("CMAKE_MSVC_RUNTIME_LIBRARY",))
        or (
            c.name in ("set_target_properties", "set_property")
            and "MSVC_RUNTIME_LIBRARY" in c.args
        )
        for c in r.calls
    )


def _has_complex_range(r: Root) -> bool:
    return any("-fcx-limited-range" in w for w in r.words())


_WIN_DEFINES = (
    "_CRT_SECURE_NO_WARNINGS",
    "_CRT_NONSTDC_NO_DEPRECATE",
    "_USE_MATH_DEFINES",
)


def _has_win_defines(r: Root) -> bool:
    defined = {re.sub(r"^[-/]D", "", w) for w in r.words()}
    return all(d in defined for d in _WIN_DEFINES)


def _finds_python(r: Root) -> bool:
    return any(
        c.name == "find_package" and c.args[:1] == ("Python3",)
        for c in r.calls
    )


def _has_venv_check(r: Root) -> bool:
    # gh-2610: an `if()` asking whether the named interpreter EXISTS, before
    # the find_package that would otherwise fail as `Could NOT find Python3`.
    # Any spelling of the variable reads the same: `${Python3_EXECUTABLE}`,
    # quoted or not.
    for c in r.calls:
        if c.name == "find_package" and c.args[:1] == ("Python3",):
            return False
        if (
            c.name == "if"
            and "EXISTS" in c.args
            and "${Python3_EXECUTABLE}" in c.args
        ):
            return True
    return False


_PC_VARS = ("JM_PC_PREFIX", "JM_PC_LIBDIR", "JM_PC_INCLUDEDIR")


class Fix(NamedTuple):
    """One fix the root template carries outside jm's managed blocks.

    ``key`` names it in the report and in ``status_allow``
    (``CMakeLists.txt:<key>``). ``platform`` is where its absence breaks the
    build, so a reader who does not target that platform can decide it is
    not theirs. ``missing`` is the report line: what goes wrong without it,
    which is what makes the finding something to act on rather than jm
    asking for its own text back. ``applies`` skips a row about a target the
    project does not declare.
    """

    key: str
    issue: str
    platform: str
    missing: str
    present: Callable[[Root], bool]
    applies: Callable[[Root], bool] = lambda r: True


FIXES: "tuple[Fix, ...]" = (
    Fix(
        "libm",
        "gh-1452",
        "all",
        "the combined library does not link libm PUBLIC, so a C consumer "
        "built through find_package() fails with undefined math symbols",
        _has_libm,
        lambda r: bool(r.shared or r.static),
    ),
    Fix(
        "static-name",
        "gh-1368",
        "Windows",
        "the static library shares the shared library's OUTPUT_NAME, so "
        "both produce <name>.lib: `ninja: error: multiple rules generate`",
        _has_static_name,
        lambda r: bool(r.shared and r.static),
    ),
    Fix(
        "export-all",
        "gh-1368",
        "Windows",
        "the shared library does not set WINDOWS_EXPORT_ALL_SYMBOLS, so its "
        "DLL exports nothing and every C consumer fails to link",
        _has_export_all,
        lambda r: bool(r.shared),
    ),
    Fix(
        "build-type",
        "gh-1368",
        "Windows (clang-cl)",
        "no default CMAKE_BUILD_TYPE before project(), so a bare configure "
        "is Debug and links the debug interpreter's python3X_d.lib",
        _has_default_build_type,
    ),
    Fix(
        "msvc-runtime",
        "gh-1368",
        "Windows (clang-cl)",
        "CMAKE_MSVC_RUNTIME_LIBRARY is not pinned to the release CRT, so a "
        "Debug build links python3X_d.lib, which only a debug Python ships",
        _has_msvc_runtime,
    ),
    Fix(
        "complex-range",
        "gh-1368",
        "Windows (clang-cl)",
        "no /clang:-fcx-limited-range, so complex multiply and divide "
        "link against __mulsc3/__divsc3, which the MSVC link lacks",
        _has_complex_range,
    ),
    Fix(
        "win-defines",
        "gh-1368",
        "Windows",
        "the CRT and math defines are missing ("
        + ", ".join(_WIN_DEFINES)
        + "): "
        "M_PI is undefined and every portable C99 call warns",
        _has_win_defines,
    ),
    Fix(
        "venv-check",
        "gh-2610",
        "all",
        "a Python3_EXECUTABLE that does not exist -- the presets' .venv, "
        "before it is created -- fails configure as CMake's bare `Could NOT "
        "find Python3` instead of saying to create the .venv and reconfigure",
        _has_venv_check,
        _finds_python,
    ),
    Fix(
        "install-block",
        "gh-1589",
        "all",
        "the install section is not jm's managed block (no \"# ── End "
        'install" line), so no packaging fix reaches it: the soname, the '
        "install-time .pc prefix, the macOS install name, the build-tree "
        "export. `jm adopt --packaging --check` shows what taking it changes",
        lambda r: r.managed_install,
    ),
)


def missing(root: Path) -> "list[Fix]":
    """The :data:`FIXES` rows the project's root ``CMakeLists.txt`` lacks.

    Empty when there is no root ``CMakeLists.txt`` (the ``make`` build
    backend has none), and never includes a row whose ``applies`` is false.
    """
    path = root / "CMakeLists.txt"
    if not LK.is_file(
        path, LK.check("whether a path missing asks about is there")
    ):
        return []
    r = parse(path.read_text(encoding="utf-8", errors="replace"))
    return [f for f in FIXES if f.applies(r) and not f.present(r)]
