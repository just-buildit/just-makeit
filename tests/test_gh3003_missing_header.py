"""A param's missing header is a note, never an error (gh-3003).

jm writes a param's header into the ``_core.h`` that names its type, and
leaves the line out when the file is not under ``native/inc``. It said nothing
about that, and the C stopped at ``unknown type name``.

GATE, both halves:

- ``apply`` and ``status`` name the param, its type, the header and the ways
  out, at exit 0. Following each way out removes the note and builds.
- jm cannot know what the build supplies, so nothing here fails either
  command: every project below gets its type in a way jm does not see, and
  each one is applied, status-checked and built.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from _compilers import default_cc  # noqa: E402
from _jmrun import run_cli, warning_lines  # noqa: E402
from just_makeit import _config as C  # noqa: E402
from just_makeit import _incpath as INC  # noqa: E402
from just_makeit import _textio  # noqa: E402
from test_gh1711_composer_owned_pointer import (  # noqa: E402
    BRIDGE_C,
    CJSON_C,
    CJSON_H,
    COMPOSER_TOML,
    PLAYLIST_C,
    PLAYLIST_H,
)
from test_gh3003_object_ref_any_order import (  # noqa: E402
    WR_H,
    _apply_and_check,
    _consumer,
    _handle_producer,
    _new,
    _no_generate_producer,
    _ok,
    build,
)

_NEEDS_BUILD = pytest.mark.skipif(
    shutil.which("cmake") is None or default_cc() is None,
    reason="no cmake / C compiler",
)

#: A foreign type, and the header its author says declares it.
FOREIGN = "demo/wr/wr.h"
SPEC = f"w:wr_t *:capsule:demo.wr:{FOREIGN}"
COMMON = '#include "demo/clib_common.h"\n'


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (path, old)
    _textio.write_text(path, text.replace(old, new))


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _textio.write_text(path, text)


def _core(proj: Path, comp: str) -> Path:
    return INC.core_h(proj, comp, C.load(proj))


def _handle(*where):
    def make(proj: Path) -> "tuple[str, str, str]":
        _handle_producer(proj, "", *where)
        (proj / "native/inc/demo/wr/wr.h").unlink()
        # The consumer was made while the header was there.
        _edit(
            _core(proj, "mm"),
            f'#include "{FOREIGN}" /* jm:header {FOREIGN} */\n',
            "",
        )
        return FOREIGN, WR_H, "mm"

    return make


def _hand_written(*where):
    def make(proj: Path) -> "tuple[str, str, str]":
        _no_generate_producer(proj, "", *where)
        header = _core(proj, "src")
        text = header.read_text(encoding="utf-8")
        header.unlink()
        spelled = "demo/src/src_core.h"
        _edit(
            _core(proj, "mm"),
            f'#include "{spelled}" /* jm:header {spelled} */\n',
            "",
        )
        return spelled, text, "mm"

    return make


def _raw(*where):
    def make(proj: Path) -> "tuple[str, str, str]":
        _consumer(proj, SPEC, *where)
        return FOREIGN, WR_H, "mm"

    return make


def _method(proj: Path) -> "tuple[str, str, str]":
    _ok(proj, "object", "mm")
    _ok(proj, "method", "mm", "set", "--return-type", "void")
    toml = proj / "objects/mm.toml"
    _edit(
        toml,
        'name = "set"\n',
        'name = "set"\nparams = [{ name = "w", type = "wr_t *",'
        f' capsule = "demo.wr", header = "{FOREIGN}" }}]\n',
    )
    # Declared and defined by hand, as the sacred files are.
    for path in (_core(proj, "mm"), proj / "native/src/mm/mm_core.c"):
        text = path.read_text(encoding="utf-8")
        assert "demo_mm_set(demo_mm_state_t *state)" in text, text
        _textio.write_text(
            path,
            text.replace(
                "demo_mm_set(demo_mm_state_t *state)",
                "demo_mm_set(demo_mm_state_t *state, wr_t *w)",
            ),
        )
    return FOREIGN, WR_H, "mm"


def _view(*extra):
    """A view's param goes to the core that declares its constructor."""

    def make(proj: Path) -> "tuple[str, str, str]":
        _ok(proj, "module", "dsp")
        _ok(proj, "object", "lo", "--module", "dsp")
        into = "lo"
        if extra:
            into = "tap"
            _ok(proj, "object", into, "--module", "dsp")
            _edit(
                proj / "objects/tap.toml",
                "[tap]\n",
                '[tap]\ndepends_on = [{ name = "lo", link = true }]\n',
            )
            _ok(proj, "apply")
        _ok(
            *(proj, "view", "lo", "Slow", "--module", "dsp"),
            *("--create-fn", "demo_slow", *extra, "--init-param", SPEC),
        )
        return FOREIGN, WR_H, into

    return make


SHAPES = {
    "object-handle": _handle(),
    "object-handle-in-module": _handle("--module", "dsp"),
    "object-hand-written": _hand_written(),
    "object-hand-written-in-module": _hand_written("--module", "dsp"),
    "capsule": _raw(),
    "capsule-in-module": _raw("--module", "dsp"),
    "method": _method,
    "view": _view(),
    "view-create-core": _view("--create-core", "tap"),
}


#: The way out offered only where the type has no producer: a producer's own
#: C includes the missing header too.
DECLARE = "declare or include it in"


def _declares(shape: str) -> bool:
    return not shape.startswith("object-")


def _notes(proj: Path, verb: str = "apply") -> "list[str]":
    """What *verb* says of a header jm left out, at exit 0 and no drift."""
    if verb == "apply":
        r = run_cli("apply", cwd=proj)
        assert r.returncode == 0, (r.stdout, r.stderr)
        # `stderr` wraps to the terminal; `warning_lines` joins it.
        said = warning_lines(r.stderr)
    else:
        r = run_cli("status", "--check", cwd=proj)
        assert r.returncode == 0, (r.stdout, r.stderr)
        said = r.stdout.splitlines()
    return [" ".join(x.split()) for x in said if "does not #include" in x]


def _json(proj: Path) -> dict:
    return json.loads(run_cli("status", "--json", cwd=proj).stdout)


# -- the note ----------------------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
def test_a_missing_header_is_a_note(tmp_path, shape):
    proj = _new(tmp_path)
    header, _text, into = SHAPES[shape](proj)
    core = INC.core_rel(into, C.load(proj))
    for verb in ("apply", "status"):
        (said,) = _notes(proj, verb)
        for part in ("_t *", header, f"no native/inc/{header}", core):
            assert part in said, said
        # Offered only where it gives a project that builds.
        assert (DECLARE in said) == _declares(shape), said
    found = _json(proj)
    (row,) = found["omitted_headers"]
    assert (row["header"], row["path"]) == (header, core)
    assert found["drift"] == 0


@pytest.mark.slow
@_NEEDS_BUILD
@pytest.mark.parametrize(
    "shape, way",
    [(s, "write") for s in SHAPES]
    + [(s, w) for s in SHAPES if _declares(s) for w in ("declare", "include")],
)
def test_each_way_out_ends_the_note_and_builds(tmp_path, shape, way):
    proj = _new(tmp_path)
    header, text, into = SHAPES[shape](proj)
    core = _core(proj, into)
    if way == "write":
        _write(proj / "native/inc" / header, text)
    elif way == "declare":
        _edit(core, COMMON, COMMON + TYPEDEF)
    else:
        _write(proj / "native/inc/demo/mine.h", WR_H)
        _edit(core, COMMON, f'{COMMON}#include "demo/mine.h" /* wr_t */\n')
    assert _notes(proj) == _notes(proj, "status") == []
    tagged = f'#include "{header}" /* jm:header {header} */'
    assert (tagged in core.read_text(encoding="utf-8")) == (way == "write")
    build(proj)


@pytest.mark.parametrize("verb", ["object", "view", "method"])
def test_the_verb_that_declares_the_param_says_it(tmp_path, verb):
    proj = _new(tmp_path)
    _ok(proj, "module", "dsp")
    _ok(proj, "object", "lo", "--module", "dsp")
    argv = {
        "object": ("object", "mm", "--init-param", SPEC),
        "view": ("view", "lo", "Slow", "--module", "dsp", "--create-fn")
        + ("demo_slow", "--init-param", SPEC),
        "method": ("method", "lo", "peek", "--module", "dsp")
        + ("--return-type", "int"),
    }[verb]
    if verb == "method":
        # A method's capsule param is TOML's; the verb re-says the note.
        _consumer(proj, SPEC)
    r = run_cli(*argv, cwd=proj)
    assert r.returncode == 0, (r.stdout, r.stderr)
    said = [x for x in warning_lines(r.stderr) if FOREIGN in x]
    assert len(said) == 1, r.stderr


def test_a_byte_that_is_not_utf8_fails_no_verb(tmp_path):
    """Every ``_core.h`` is read for the note, so one Latin-1 comment in any
    of them stopped ``object``, ``method`` and ``view`` with a traceback."""
    proj = _new(tmp_path)
    _ok(proj, "object", "aa")
    _ok(proj, "object", "bb")
    _ok(proj, "module", "dsp")
    _ok(proj, "object", "lo", "--module", "dsp")
    core = _core(proj, "aa")
    core.write_bytes(core.read_bytes() + b"/* caf\xe9 */\n")
    for argv in (
        ("object", "mm", "--init-param", SPEC),
        ("method", "bb", "peek", "--return-type", "int"),
        ("view", "lo", "Slow", "--module", "dsp", "--create-fn", "demo_slow"),
    ):
        r = run_cli(*argv, cwd=proj)
        assert r.returncode == 0, (argv, r.stdout, r.stderr)
        said = [x for x in warning_lines(r.stderr) if FOREIGN in x]
        assert len(said) == 1, (argv, r.stderr)


@pytest.mark.parametrize("where", ["wr", "dist"])
def test_a_header_the_status_copy_leaves_out_is_not_noted(tmp_path, where):
    """`status` replays on a copy with no nested checkout and no ``dist/``.
    The header is there, and the project is what is asked."""
    proj = _new(tmp_path)
    header = f"demo/{where}/wr.h"
    _consumer(proj, f"w:wr_t *:capsule:demo.wr:{header}")
    assert len(_json(proj)["omitted_headers"]) == 1
    _write(proj / "native/inc" / header, WR_H)
    _write(proj / f"native/inc/demo/{where}/.git", "gitdir: elsewhere\n")
    # Asked before `apply` writes the include, which would answer by itself.
    assert _json(proj)["omitted_headers"] == []
    assert _notes(proj) == _notes(proj, "status") == []


@pytest.mark.slow
@_NEEDS_BUILD
@pytest.mark.parametrize("inc", [f'"{FOREIGN}"', f"<{FOREIGN}>"])
def test_the_authors_own_include_of_it_ends_the_note(tmp_path, inc):
    """The advice followed to the letter: the header is in a directory of the
    author's, and ``_core.h`` includes it by the path the param gives."""
    proj = _new(tmp_path)
    _write(proj / "sdk" / FOREIGN, WR_H)
    _consume(proj, "", ["${CMAKE_SOURCE_DIR}/sdk"])
    assert len(_notes(proj)) == 1
    _edit(_core(proj, "mm"), COMMON, f"{COMMON}/*\n#include {inc}\n*/\n")
    assert len(_notes(proj)) == 1, "a commented-out include is not one"
    _edit(_core(proj, "mm"), f"/*\n#include {inc}\n*/\n", f"#include {inc}\n")
    assert _notes(proj) == _notes(proj, "status") == []
    build(proj)


def test_an_include_jm_wrote_is_not_called_left_out(tmp_path):
    """The header went away after jm wrote its include, which stays."""
    proj = _new(tmp_path)
    _write(proj / "native/inc" / FOREIGN, WR_H)
    _consumer(proj, SPEC)
    (proj / "native/inc" / FOREIGN).unlink()
    assert _notes(proj) == _notes(proj, "status") == []
    text = _core(proj, "mm").read_text(encoding="utf-8")
    assert f"/* jm:header {FOREIGN} */" in text


@pytest.mark.parametrize("ctype", ["void *", "const uint8_t *"])
def test_a_type_that_needs_no_header_is_not_noted(tmp_path, ctype):
    proj = _new(tmp_path)
    _consumer(proj, f"w:{ctype}:capsule:demo.wr:{FOREIGN}")
    assert _notes(proj) == _notes(proj, "status") == []


def test_a_const_after_the_type_is_still_jms_own_use(tmp_path):
    proj = _new(tmp_path)
    _consumer(proj, f"w:wr_t const *:capsule:demo.wr:{FOREIGN}")
    text = _core(proj, "mm").read_text(encoding="utf-8")
    assert "wr_t const *" in text
    assert len(_notes(proj)) == len(_notes(proj, "status")) == 1


def test_a_capsule_named_like_the_type_does_not_name_it(tmp_path):
    """jm writes the capsule's name into ``_core.h``, in its doc line."""
    proj = _new(tmp_path)
    _consumer(proj, f"w:wr_t *:capsule:demo.wr_t:{FOREIGN}")
    assert "demo.wr_t" in _core(proj, "mm").read_text(encoding="utf-8")
    assert len(_notes(proj)) == 1


def test_status_counts_it_on_its_closing_line(tmp_path):
    """Both closings: a clean project, and one with a file missing."""
    proj = _new(tmp_path)
    _consumer(proj, SPEC)
    for rc in (0, 1):
        r = run_cli("status", "--check", cwd=proj)
        assert r.returncode == rc, (r.stdout, r.stderr)
        assert "1 omitted header" in r.stdout, r.stdout
        (proj / "native/src/mm/mm_ext.c").unlink(missing_ok=True)


def test_a_header_jm_is_about_to_write_is_not_noted(tmp_path):
    """``lo`` is declared and not generated yet: `status` says MISSING."""
    proj = _new(tmp_path)
    _consumer(proj, "w:demo_lo_state_t *:capsule:demo.lo:demo/lo/lo_core.h")
    assert len(_notes(proj)) == 1
    _write(proj / "objects/lo.toml", "[lo]\n")
    found = _json(proj)
    assert found["omitted_headers"] == []
    missing = [e["path"] for e in found["entries"] if e["state"] == "missing"]
    assert "native/inc/demo/lo/lo_core.h" in missing, found["entries"]


# -- a type jm does not see: no exit code changes ----------------------------


def _consume(proj: Path, lines: str, dirs: "list[str] | tuple" = ()) -> None:
    """``mm`` naming the absent :data:`FOREIGN`, with *lines* of the author's
    in its ``_core.h`` and *dirs* as its ``extra_include_dirs``."""
    _consumer(proj, SPEC)
    if dirs:
        listed = ", ".join(f'"{d}"' for d in dirs)
        _edit(
            proj / "objects/mm.toml",
            "[mm]\n",
            f"[mm]\nextra_include_dirs = [{listed}]\n",
        )
    if lines:
        _edit(_core(proj, "mm"), COMMON, COMMON + lines)


def _core_line(lines: str, *dirs: str, vendored: bool = True):
    def make(proj: Path) -> None:
        if vendored:
            _write(proj / "third_party/v/wr.h", WR_H)
        _consume(proj, lines, dirs)

    return make


THIRD = "${CMAKE_SOURCE_DIR}/third_party"


def _my_header(text: "str | bytes", lines: str = '#include "demo/mine.h"\n'):
    """The type arrives through a header of the project's own."""

    def make(proj: Path) -> None:
        path = proj / "native/inc/demo/mine.h"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text if isinstance(text, bytes) else text.encode()
        path.write_bytes(data)
        _write(proj / "native/inc/demo/real.h", WR_H)
        _consume(proj, lines)

    return make


def _cmake(line: str, lines: str = ""):
    """*line* in the root CMakeLists, ahead of every target."""

    def make(proj: Path) -> None:
        _write(proj / "third_party/v/wr.h", WR_H)
        _consume(proj, lines)
        top = proj / "CMakeLists.txt"
        at = "# ── Components (add_subdirectory"
        _edit(top, at, f"{line}\n{at}")

    return make


def _two_sdks(mine: str):
    """``aa`` and ``mm`` each find a ``types.h``, in their own directories:
    only ``mm``'s declares the type."""

    def make(proj: Path) -> None:
        a = proj / "sdk/a"
        b = proj / "sdk/b"
        _write(a / "types.h", "typedef int other_t;\n")
        _write(b / "types.h", WR_H)
        _ok(proj, "object", "aa")
        _edit(
            proj / "objects/aa.toml",
            "[aa]\n",
            f'[aa]\nextra_include_dirs = ["{a.as_posix()}"]\n',
        )
        _consume(proj, "#include <types.h>\n", [mine.format(b=b.as_posix())])

    return make


def _from_the_source_dir(proj: Path) -> None:
    """``inc`` is ``native/src/mm/inc`` to CMake, and not the root's."""
    _write(proj / "inc/types.h", "typedef int other_t;\n")
    _write(proj / "native/src/mm/inc/types.h", WR_H)
    _consume(proj, "#include <types.h>\n", ["inc"])


def _shadowed(proj: Path) -> None:
    """A directory the author's CMake puts ahead of ``native/inc`` holds the
    ``mine.h`` the compiler reads; the one jm would read declares nothing."""
    _write(proj / "native/inc/demo/mine.h", "typedef int other_t;\n")
    _write(proj / "ahead/demo/mine.h", WR_H)
    _consume(proj, '#include "demo/mine.h"\n')
    _edit(
        proj / "CMakeLists.txt",
        "# ── Components (add_subdirectory",
        "include_directories(BEFORE ${CMAKE_SOURCE_DIR}/ahead)\n"
        "# ── Components (add_subdirectory",
    )


TYPEDEF = "typedef struct wr wr_t;\n"


#: The review's B1: what a header can put round a declaration.
WRAPPERS = {
    "arms-open-two-structs": "#ifdef WR_BIG\nstruct cfg_big {{\n#else\n"
    "struct cfg {{\n#endif\n int m;\n}};\n{0}",
    "arms-typedef-struct": "#ifdef WR_BIG\ntypedef struct big {{\n#else\n"
    "typedef struct {{\n#endif\n int m;\n}} cfg_t;\n{0}",
    "arms-attribute-struct": "#ifdef _MSC_VER\n__declspec(align(8)) struct "
    "cfg {{\n#else\nstruct __attribute__((aligned(8))) cfg {{\n#endif\n"
    " int m;\n}};\n{0}",
    "cplusplus-namespace": "#ifdef __cplusplus\nnamespace x {{\n#endif\n{0}"
    "#ifdef __cplusplus\n}}\n#endif\n",
    "cplusplus-namespace-extern": "#ifdef __cplusplus\nnamespace x {{\n"
    'extern "C" {{\n#endif\n{0}#ifdef __cplusplus\n}}\n}}\n#endif\n',
    "cplusplus-extern": '#ifdef __cplusplus\nextern "C" {{\n#endif\n{0}'
    "#ifdef __cplusplus\n}}\n#endif\n",
    "inline-arms": "static inline int f(int a) {{\n#if 1\n if (a) {{\n#else\n"
    " if (!a) {{\n#endif\n return 1; }}\n return 0;\n}}\n{0}",
    "dead-brace": "#if 0\n{{\n#endif\n{0}",
    "macro-brace": "#define END }}\nstatic inline int f(void) {{ return 1; "
    "END\n{0}",
    "live-arm": "#if 1\n{0}#endif\n",
    "else-arm": "#if 0\ntypedef int other_t;\n#else\n{0}#endif\n",
    "guard": "#ifndef WR_T\n#define WR_T\n{0}#endif\n",
    "after-a-comment": "/* a { brace */ // and another {{\n{0}",
    "after-a-string": 'static const char *const s = "{{ /*";\n{0}',
    "behind-a-macro": "#define TYPE(...) __VA_ARGS__\nTYPE({0})\n",
    "pragma": "#pragma pack(push, 1)\n{0}#pragma pack(pop)\n",
}


def _wrapped(wrapper: str) -> str:
    text = WRAPPERS[wrapper].replace("{{", "{").replace("}}", "}")
    return text.replace("{0}", TYPEDEF)


def _first_line_bom(proj: Path) -> None:
    data = b'\xef\xbb\xbf#include "demo/real.h"\n'
    _my_header(data)(proj)


def _put_aside(where: str, checkout: bool = False):
    """The header and its directory are what `status`'s copy has not got."""

    def make(proj: Path) -> None:
        _write(proj / where / "v/wr.h", WR_H)
        if checkout:
            _write(proj / where / ".git", "gitdir: elsewhere\n")
        _consume(
            proj, "#include <v/wr.h>\n", [f"${{CMAKE_SOURCE_DIR}}/{where}"]
        )

    return make


def _cmake_aside(proj: Path) -> None:
    """The root includes a CMake file that is in a ``dist/``."""
    _write(proj / "dist/opts.cmake", "add_compile_definitions(wr_t=void)\n")
    _cmake("include(${CMAKE_SOURCE_DIR}/dist/opts.cmake)")(proj)


def _public_define(proj: Path) -> None:
    _edit(
        proj / "just-makeit.toml",
        "[project]\n",
        '[project]\npublic_defines = ["wr_t=void"]\n',
    )
    _ok(proj, "apply")
    _consume(proj, "")


def _file_set(proj: Path) -> None:
    _cmake(
        "add_library(sdk INTERFACE)\n"
        f"target_sources(sdk INTERFACE FILE_SET HEADERS BASE_DIRS {THIRD}"
        f" FILES {THIRD}/v/wr.h)\nlink_libraries(sdk)",
        "#include <v/wr.h>\n",
    )(proj)


def _written_later(proj: Path) -> None:
    """A step of the author's writes the header just before the build."""
    _consume(proj, f'#include "{FOREIGN}"\n')


BUILDS = {
    "quoted": _core_line('#include "v/wr.h" /* mine */\n', THIRD),
    "angled": _core_line("  #  include <v/wr.h> // mine\n", THIRD),
    "relative-extra-dir": _core_line(
        '#include "v/wr.h"\n', "../../../third_party"
    ),
    "typedef": _core_line(TYPEDEF),
    "typedef-list": _core_line("typedef struct wr { int n; } *wr_p, wr_t;\n"),
    "define": _core_line("struct wr;\n#define wr_t struct wr\n"),
    "macro-argument": _core_line(
        "#define HANDLE(n) typedef struct n##_s n\nHANDLE(wr_t);\n"
    ),
    "macro-paste": _core_line(
        "#define HANDLE(n) \\\n    typedef struct n n##_t\nHANDLE(wr);\n"
    ),
    "macro-object-paste": _core_line(
        "#define PAIR wr##_t\ntypedef struct wr PAIR;\n"
    ),
    "macro-digraph-paste": _core_line(
        "#define HANDLE(n) typedef struct n n%:%:_t\nHANDLE(wr);\n"
    ),
    "macro-jm-prefix": _core_line(
        "#define JM_OPQ(n) typedef struct n n##_t\nJM_OPQ(wr);\n"
    ),
    "macro-body": _core_line(
        "#define HANDLES typedef struct wr wr_t\nHANDLES;\n"
    ),
    "include-macro": _core_line(
        '#define WR_AT "v/wr.h"\n#include WR_AT\n', THIRD
    ),
    "forced-include": _cmake(
        "add_compile_options("
        '"SHELL:-include ${CMAKE_SOURCE_DIR}/third_party/v/wr.h")'
    ),
    "build-defines-it": _cmake("add_compile_definitions(wr_t=void)"),
    "shadowed": _shadowed,
    # The review of 73573d88, B2: the directories are the component's own.
    "two-sdks": _two_sdks("{b}"),
    "two-sdks-one-a-variable": _two_sdks("${{CMAKE_SOURCE_DIR}}/sdk/b"),
    "dir-from-the-source-dir": _from_the_source_dir,
    # B4: a directive spelled so that the line reader does not see it.
    "comment-then-include": _my_header(
        TYPEDEF, '/* real */ #include "demo/real.h"\n'
    ),
    "comment-inside-include": _my_header(
        TYPEDEF, '#/**/include "demo/real.h"\n'
    ),
    "comment-over-lines-inside-include": _my_header(
        TYPEDEF, '#/*\n*/include/*\n*/ "demo/real.h"\n'
    ),
    "digraph-include": _my_header(TYPEDEF, '%:include "demo/real.h"\n'),
    "import": _my_header(TYPEDEF, '#import "demo/real.h"\n'),
    "continued-include": _my_header(
        TYPEDEF, '#inc\\\nlude "demo/re\\\nal.h"\n'
    ),
    "bom-then-include": _first_line_bom,
    "name-continued": _my_header("typedef struct wr wr_\\\nt;\n"),
    "in-dist": _put_aside("dist/sdk"),
    "in-build": _put_aside("build-sdk"),
    "in-a-submodule": _put_aside("third_party/sdk", checkout=True),
    "cmake-file-aside": _cmake_aside,
    "file-set": _file_set,
    "public-define": _public_define,
    "written-later": _written_later,
    **{
        f"wrapped-{w}": _my_header(f"#pragma once\n{_wrapped(w)}")
        for w in WRAPPERS
    },
}


@pytest.mark.slow
@_NEEDS_BUILD
@pytest.mark.parametrize("shape", BUILDS)
def test_a_project_that_builds_passes_both_commands(tmp_path, shape):
    proj = _new(tmp_path)
    BUILDS[shape](proj)
    _apply_and_check(proj)
    if shape == "written-later":
        _write(proj / "native/inc" / FOREIGN, WR_H)
    build(proj)


@pytest.mark.slow
@_NEEDS_BUILD
@pytest.mark.parametrize("flags", ["-include {h}", "-Dwr_t=void"])
def test_flags_in_the_environment_supply_it(tmp_path, monkeypatch, flags):
    proj = _new(tmp_path)
    _consume(proj, "")
    _write(tmp_path / "env/wr.h", WR_H)
    monkeypatch.setenv("CFLAGS", flags.format(h=tmp_path / "env/wr.h"))
    _apply_and_check(proj)
    build(proj)


# -- a composer's owned pointer: jm writes that include, there or not --------

_FRAME_H = 'header = "studio/playlist/playlist_core.h"\n'
_FRAME = f'object = "frame"\n{_FRAME_H}'
DESC = "studio/desc/desc.h"
DESC_H = '#pragma once\n#include "studio/playlist/playlist_core.h"\n'
_OBJECT = f'object = "frame"\nheader = "{DESC}"\n'
_CAPSULE = (
    f'type = "desc_t *"\ncapsule = "studio.frame.desc"\nheader = "{DESC}"\n'
)


def _studio(tmp_path: Path, spelling: str) -> Path:
    """gh-1711's composer, its backing in a jm object so that jm wrote every
    line of the build, with *spelling* for the owned-pointer field."""
    _ok(tmp_path, "new", "studio")
    root = tmp_path / "studio"
    dbl = ("--arg-type", "double", "--return-type", "double")
    _ok(root, "object", "frame", "--state", "n:int:0", *dbl)
    _ok(
        *(root, "property", "frame", "_capsule", "--type", "capsule"),
        *("--capsule", "studio.frame.desc"),
    )
    cpx = ("--arg-type", "void", "--return-type", "float _Complex")
    _ok(root, "object", "clip", "--state", "level:double:0.0", *cpx)
    _ok(root, "object", "backing", "--no-step")
    backing = root / "native/src/backing"
    _write(root / "native/inc/studio/playlist/playlist_core.h", PLAYLIST_H)
    _write(root / "native/inc/cJSON.h", CJSON_H)
    parts = {"cJSON": CJSON_C, "playlist": PLAYLIST_C, "bridge": BRIDGE_C}
    core = backing / "backing_core.c"
    text = core.read_text(encoding="utf-8")
    for name, code in parts.items():
        _write(backing / f"{name}.inc", code)
        text += f'#include "{name}.inc"\n'
    _write(core, text)
    assert COMPOSER_TOML.count(_FRAME) == 1
    toml = root / "just-makeit.toml"
    _write(
        toml,
        toml.read_text(encoding="utf-8")
        + COMPOSER_TOML.replace(_FRAME, spelling),
    )
    return root


def _top(line: str):
    def put(root: Path) -> None:
        top = root / "CMakeLists.txt"
        at = "# ── Components (add_subdirectory"
        _edit(top, at, f"{line}\n{at}")

    return put


def _beside(root: Path) -> None:
    _write(root.parent / "shared/include" / DESC, DESC_H)
    _top("include_directories(${CMAKE_SOURCE_DIR}/../shared/include)")(root)


def _submodule(root: Path) -> None:
    _write(root / "third_party/studio/include" / DESC, DESC_H)
    _write(root / "third_party/studio/.git", "gitdir: elsewhere\n")
    _top(
        "include_directories(${CMAKE_SOURCE_DIR}/third_party/studio/include)"
    )(root)


def _sdk(root: Path) -> None:
    sdk = root.parent / "sdk"
    _write(sdk / "include" / DESC, DESC_H)
    _write(
        sdk / "CMakeLists.txt",
        "add_library(sdk INTERFACE)\n"
        "target_include_directories(sdk INTERFACE"
        " ${CMAKE_CURRENT_SOURCE_DIR}/include)\n",
    )
    _top("add_subdirectory(../sdk sdk)\nlink_libraries(sdk)")(root)


def _generated(root: Path) -> None:
    _write(root / "cmake/desc.h.in", DESC_H)
    _top(
        "configure_file(cmake/desc.h.in"
        f" ${{CMAKE_BINARY_DIR}}/gen/{DESC} COPYONLY)\n"
        "include_directories(${CMAKE_BINARY_DIR}/gen)"
    )(root)


def _c_dep_submodule(root: Path) -> None:
    """A ``c_deps`` directory that is another checkout, so that a walk of the
    project's own files never enters it."""
    sdk = root / "native/src/sdk"
    _write(sdk / "include" / DESC, DESC_H)
    _write(sdk / ".git", "gitdir: elsewhere\n")
    _write(
        sdk / "CMakeLists.txt",
        "add_library(sdk_core OBJECT sdk.c)\n"
        "set_property(DIRECTORY ${CMAKE_SOURCE_DIR} APPEND PROPERTY\n"
        "  INCLUDE_DIRECTORIES ${CMAKE_CURRENT_SOURCE_DIR}/include)\n",
    )
    _write(sdk / "sdk.c", "int sdk_one(void) { return 1; }\n")
    toml = root / "just-makeit.toml"
    _edit(
        toml,
        "[project]\n",
        '[project]\nc_deps = ["sdk"]\n'
        'status_allow = ["CMakeLists.txt:sdk_core"]\n',
    )


def _in_tree(root: Path) -> None:
    _write(root / "shared" / DESC, DESC_H)
    _top("include_directories(${CMAKE_SOURCE_DIR}/shared)")(root)


def _declared_dir(root: Path, spelled: str) -> None:
    """The directory is the module's ``extra_include_dirs``, and the
    backing's, whose C reads the bridge too."""
    _write(root / "shared" / DESC, DESC_H)
    line = f'extra_include_dirs = ["{spelled}"]\n'
    toml = root / "just-makeit.toml"
    _edit(toml, "[module.playlist]\n", f"[module.playlist]\n{line}")
    frag = root / "objects/backing.toml"
    _edit(frag, "[backing]\n", f"[backing]\n{line}")


def _variable_dir(root: Path) -> None:
    _declared_dir(root, "${CMAKE_SOURCE_DIR}/shared")


def _relative_dir(root: Path) -> None:
    _declared_dir(root, "../../../shared")


def _options_file(root: Path) -> None:
    """The command is in a file the root includes."""
    _write(root / "shared" / DESC, DESC_H)
    _write(
        root / "cmake/dirs.cmake",
        "include_directories(${CMAKE_SOURCE_DIR}/shared)\n",
    )
    _top("include(${CMAKE_SOURCE_DIR}/cmake/dirs.cmake)")(root)


def _backing_dir(root: Path) -> None:
    """Only the backing object names the directory; the composer's binding
    has it by linking the backing's core."""
    _write(root / "shared" / DESC, DESC_H)
    _edit(
        root / "objects/backing.toml",
        "[backing]\n",
        '[backing]\nextra_include_dirs = ["${CMAKE_SOURCE_DIR}/shared"]\n',
    )


def test_a_composer_header_that_is_missing_is_left_to_the_compiler(tmp_path):
    """The generated bridge includes it, so the compiler names the file."""
    root = _studio(tmp_path, _OBJECT)
    assert _notes(root) == _notes(root, "status") == []
    bridge = root / "native/inc/studio/playlist/playlist_bridge.h"
    assert f'#include "{DESC}"' in bridge.read_text(encoding="utf-8")


@pytest.mark.slow
@_NEEDS_BUILD
@pytest.mark.parametrize("spelling", [_OBJECT, _CAPSULE], ids=["obj", "cap"])
@pytest.mark.parametrize(
    "supply",
    [
        _beside,
        _submodule,
        _sdk,
        _c_dep_submodule,
        _generated,
        _in_tree,
        _options_file,
        _variable_dir,
        _relative_dir,
        _backing_dir,
        "CPATH",
    ],
    ids=lambda s: s if isinstance(s, str) else s.__name__.strip("_"),
)
def test_a_composer_header_the_build_finds_passes_both_commands(
    tmp_path, monkeypatch, supply, spelling
):
    root = _studio(tmp_path, spelling)
    if supply == "CPATH":
        _write(tmp_path / "env" / DESC, DESC_H)
        monkeypatch.setenv("CPATH", str(tmp_path / "env"))
    else:
        supply(root)
    _ok(root, "apply")
    _ok(root, "status", "--check")
    build(root)
