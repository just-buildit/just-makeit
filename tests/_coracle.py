"""The compilers as the oracle for `just_makeit._ctext` (gh-3014).

`_ctext` must read C the way gcc does under c99, gnu99, gnu11 and gnu17,
and say "cannot tell" wherever they -- or gcc and clang -- differ. A test
that lexed both sides with `_ctext` would pass a mistake both share, so
these helpers ask the compilers themselves:

- `raw_starts` -- where clang's raw lexer (``-dump-raw-tokens``) starts
  each token, under one standard, as character offsets into the text;
- `live_sentinels` -- which ``#pragma`` sentinels survive ``cc -E`` under
  one standard, i.e. which points of the text the preprocessor keeps.

A missing compiler FAILS (`need`): jm needs one to build, and CI has both.
Many texts go to one compiler run, so the gate stays fast.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from _compilers import find_compiler, find_gnu_cc

#: The standards jm builds with: its CMake default, its make backend's,
#: and the two a project may ask for.
STANDARDS = ("c99", "gnu99", "gnu11", "gnu17")


def need(name: str) -> str:
    """The path of compiler *name*; fail, never skip, when it is absent."""
    path = find_compiler(name)
    assert path, (
        f"{name} is not on PATH: the gh-3014 lexer gate needs it as its "
        "oracle (a missing compiler fails the gate, it does not skip it)"
    )
    return path


def liveness_compilers() -> "list[str]":
    """Every compiler the liveness gate runs: clang, and GNU gcc.

    GNU gcc is required on Linux, where jm's CI image has it; on macOS
    ``gcc`` is Apple clang, so a GNU gcc counts there only if installed.
    """
    out = [need("clang")]
    gcc = find_gnu_cc()
    assert gcc or not sys.platform.startswith("linux"), (
        "no GNU gcc on PATH: the gh-3014 lexer gate needs it on Linux"
    )
    if gcc:
        out.append(gcc)
    return out


def _write(d: Path, texts: "list[str]") -> "list[Path]":
    paths = []
    for k, t in enumerate(texts):
        p = d / f"t{k}.c"
        p.write_bytes(t.encode("utf-8", "surrogateescape"))
        paths.append(p)
    return paths


_RECORD = re.compile(
    r"^([a-z_]+) '(.*?)'\t(?: \[.*?\])?\tLoc=<(.*?):(\d+):(\d+)>$",
    re.M | re.S,
)


def _line_byte_starts(raw: bytes) -> "list[int]":
    return [0] + [m.end() for m in re.finditer(rb"\r\n|\r|\n", raw)]


def raw_starts(texts: "list[str]", std: str) -> "list[set[int]]":
    """Where clang's raw lexer starts each token of each text.

    Whitespace runs are left out; comments are tokens. Offsets are
    characters of the text, from clang's line and byte column.
    """
    clang = need("clang")
    with tempfile.TemporaryDirectory() as d:
        paths = _write(Path(d), texts)
        r = subprocess.run(
            [clang, "-cc1", f"-std={std}", "-dump-raw-tokens",
             *map(str, paths)],
            capture_output=True,
            cwd=d,
        )  # fmt: skip
        out = (r.stdout + r.stderr).decode("utf-8", "surrogateescape")
        index = {str(p): k for k, p in enumerate(paths)}
        index.update({p.name: k for k, p in enumerate(paths)})
        raws = [p.read_bytes() for p in paths]
    starts: "list[set[int]]" = [set() for _ in texts]
    lines = [_line_byte_starts(b) for b in raws]
    chars = [
        [0] + [m.end() for m in re.finditer(r"\r\n|\r|\n", t)] for t in texts
    ]
    for m in _RECORD.finditer(out):
        kind, spelling, path, line, col = m.groups()
        if kind == "unknown" and not spelling.strip(" \t\r\n\f\v\x00"):
            continue
        k = index.get(path)
        if k is None:
            continue
        at = lines[k][int(line) - 1]
        head = raws[k][at : at + int(col) - 1]
        at = chars[k][int(line) - 1] + len(
            head.decode("utf-8", "surrogateescape")
        )
        # clang starts a token at the splice before it, gcc after: count
        # both from the first character that is no splice (``??/`` is one
        # under c99's trigraphs)
        splice = _SPLICE_C99 if std == "c99" else _SPLICE
        while True:
            m = splice.match(texts[k], at)
            if not m:
                break
            at = m.end()
        starts[k].add(at)
    return starts


def lexer_starts(lx) -> "set[int]":
    """The token starts `_ctext` gives, as clang's raw lexer counts them.

    A directive is its parts; an ``#include <...>`` name is left out,
    because the raw lexer does not know it is one.
    """
    out = set()
    for t in lx.all:
        for p in t.parts or (t,):
            if p.kind == "header" and p.text.startswith("<"):
                continue
            out.add(p.start)
    return out


_SPLICE = re.compile(r"\\[ \t\f\v\x00]*(?:\r\n|\n|\r)")
_SPLICE_C99 = re.compile(r"(?:\\|\?\?/)[ \t\f\v\x00]*(?:\r\n|\n|\r)")
_LINE_START = re.compile(r"(?:\r\n|\r|\n)")


def instrument(text: str, tag: str) -> "tuple[str, list[str]]":
    """*text* with a ``#pragma`` sentinel line before every line it can.

    Every ``#include`` is blanked to spaces first, so no header is needed:
    an include changes macros, and the gate checks only what a constant
    condition decides. A sentinel then goes at the start of each line the
    lexer reads as a gap (not inside a comment, a literal or a directive)
    and that no splice joins to the line before. Returns the new text and
    the sentinel names in order.
    """
    from just_makeit import _ctext

    text = _blank_includes(text)
    lx = _ctext.lex(text)
    out, names, pos = [], [], 0
    points = [0] + [m.end() for m in _LINE_START.finditer(text)]
    joined = {m.end() for m in _SPLICE.finditer(text)}
    for p in points:
        inside = lx.token_at(p)
        if (inside is not None and inside.start < p) or p in joined:
            continue
        name = f"JMSENT_{tag}_{len(names)}"
        out += [text[pos:p], f"#pragma {name}\n"]
        names.append(name)
        pos = p
    out.append(text[pos:])
    return "".join(out), names


def _blank_includes(text: str) -> str:
    from just_makeit import _ctext

    chars = list(text)
    for t in _ctext.lex(text).all:
        if t.kind != "directive":
            continue
        d = _ctext.directive_parts(t)
        if d.name is not None and d.name.logical in _INCLUDE_NAMES:
            for k in range(t.start, t.end):
                if chars[k] not in "\r\n":
                    chars[k] = " "
    return "".join(chars)


_INCLUDE_NAMES = ("include", "include_next", "import")


def live_sentinels(cc: str, texts: "list[str]", std: str) -> "set[str]":
    """The sentinel names ``cc -E -std=<std>`` keeps, over all *texts*.

    Few compiler runs: a wrapper includes the texts, and an included file
    is read on its own -- its own conditional stack, its own comments --
    so the texts cannot change each other's structure. (A macro one text
    defines reaches the next, which changes only what the lexer calls
    None.) A ``JMEND`` pragma after each include shows the run got past
    it: gcc stops reading at an unterminated raw string, so the text that
    stopped it runs alone and the rest in a new wrapper.
    """
    kept: "set[str]" = set()
    with tempfile.TemporaryDirectory() as d:
        paths = _write(Path(d), texts)
        todo = list(range(len(paths)))
        while todo:
            wrapper = Path(d) / "all.c"
            wrapper.write_text(
                "".join(
                    f'#include "{paths[k].name}"\n#pragma JMEND_{k}\n'
                    for k in todo
                ),
                encoding="utf-8",
            )
            r = subprocess.run(
                [cc, f"-std={std}", "-E", "-P", "-w", str(wrapper)],
                capture_output=True,
                cwd=d,
                env={**os.environ, "LC_ALL": "C"},
            )
            out = r.stdout.decode("utf-8", "surrogateescape")
            kept |= set(re.findall(r"JMSENT_\w+", out))
            ended = set(re.findall(r"JMEND_(\d+)", out))
            done = 0
            while done < len(todo) and str(todo[done]) in ended:
                done += 1
            if done == len(todo):
                break
            if done == 0:
                todo = todo[1:]  # it ran alone, and stopped itself
            else:
                todo = todo[done:]
    return kept
