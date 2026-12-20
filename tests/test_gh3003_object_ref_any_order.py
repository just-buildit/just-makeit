"""An ``object`` init-param resolves the same in any declaration order.

GATE: an ``object`` reference ``jm`` accepts at the command line is one
``apply`` and ``status --check`` accept too, wherever its producer is
declared.

gh-3003: ``jm view`` resolved ``object:src`` against the project's whole
manifest, while ``apply`` and ``status`` resolved it against the scratch
manifest their replay was still building. A producer replayed after its
consumer had published nothing there yet, so the same manifest was refused
("component 'src' publishes no capsule") or accepted by declaration order.

The shapes below are the lookups of one component by another that went the
same way: a later view's class, a standalone producer, and a ``handle``
module or ``no_generate`` object, which the replay never holds at all.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from _cmake import PYTHON3_ARG  # noqa: E402
from _compilers import default_cc  # noqa: E402
from _jmrun import run_cli  # noqa: E402
from just_makeit import _config as C  # noqa: E402

_NO_TOOLCHAIN = shutil.which("cmake") is None or default_cc() is None


def _ok(proj: Path, *args: str) -> None:
    r = run_cli(*args, cwd=proj)
    assert r.returncode == 0, (args, r.stdout, r.stderr)


def _new(tmp_path: Path) -> Path:
    _ok(tmp_path, "new", "demo")
    return tmp_path / "demo"


def _publish(proj: Path, comp: str, *where: str) -> None:
    _ok(
        proj,
        "property",
        comp,
        "_capsule",
        *where,
        "--type",
        "capsule",
        "--capsule",
        f"demo.{comp}",
    )


def _apply_and_check(proj: Path) -> None:
    _ok(proj, "apply")
    _ok(proj, "status", "--check")


def _view_same_module(proj: Path, order: str) -> None:
    _ok(proj, "module", "dsp")
    names = ["lo", "src"] if order == "consumer_first" else ["src", "lo"]
    for n in names:
        _ok(proj, "object", n, "--module", "dsp")
    _publish(proj, "src", "--module", "dsp")
    _view(proj, "s:object:src")


def _view(proj: Path, param: str) -> None:
    _ok(
        proj,
        "view",
        "lo",
        "FromSrc",
        "--module",
        "dsp",
        "--create-fn",
        "demo_lo_from_src",
        "--init-param",
        param,
    )


def _view_other_module(proj: Path, order: str) -> None:
    """Modules replay in load order, which is their names sorted."""
    gen = "zzz" if order == "consumer_first" else "aaa"
    for mod, comp in (("dsp", "lo"), (gen, "src")):
        _ok(proj, "module", mod)
        _ok(proj, "object", comp, "--module", mod)
    _publish(proj, "src", "--module", gen)
    _view(proj, "s:object:src")


def _view_of_a_view_class(proj: Path, order: str) -> None:
    """The producer's class is itself a view, replayed with its parent."""
    _ok(proj, "module", "dsp")
    names = ["lo", "src"] if order == "consumer_first" else ["src", "lo"]
    for n in names:
        _ok(proj, "object", n, "--module", "dsp")
    _publish(proj, "src", "--module", "dsp")
    _ok(
        proj,
        "view",
        "src",
        "SrcAlt",
        "--module",
        "dsp",
        "--create-fn",
        "demo_src_alt",
    )
    _view(proj, "s:object:src.SrcAlt")


def _module_object(proj: Path, order: str) -> None:
    """A consumer object, placed before its producer with ``--before``; its
    method and property replay while the producer has published nothing."""
    _ok(proj, "module", "dsp")
    _ok(proj, "object", "src", "--module", "dsp")
    _publish(proj, "src", "--module", "dsp")
    before = ["--before", "src"] if order == "consumer_first" else []
    _ok(
        proj,
        "object",
        "lo",
        "--module",
        "dsp",
        *before,
        "--init-param",
        "s:object:src",
    )
    _ok(
        proj, "method", "lo", "peek", "--module", "dsp", "--return-type", "int"
    )
    _ok(proj, "property", "lo", "n", "--module", "dsp", "--type", "size_t")


def _standalone_objects(proj: Path, order: str) -> None:
    """Standalone objects replay in manifest order: here, by section."""
    prod = "zz" if order == "consumer_first" else "aa"
    _ok(proj, "object", prod)
    _publish(proj, prod)
    _ok(proj, "object", "mm", "--init-param", f"s:object:{prod}")
    _ok(proj, "method", "mm", "peek", "--return-type", "int")


def _standalone_over_module(proj: Path, order: str) -> None:
    """Standalone objects always replay before module ones."""
    _ok(proj, "module", "gen")
    _ok(proj, "object", "src", "--module", "gen")
    _publish(proj, "src", "--module", "gen")
    _ok(proj, "object", "mm", "--init-param", "s:object:src")
    _ok(proj, "method", "mm", "peek", "--return-type", "int")


def _consumer(proj: Path, param: str, *where: str) -> None:
    """``mm`` taking *param*, standalone or in a module of its own."""
    if where:
        _ok(proj, "module", where[1])
    _ok(proj, "object", "mm", *where, "--init-param", param)
    _ok(proj, "method", "mm", "peek", *where, "--return-type", "int")


#: The handle's backing, whole in its header, so the project builds.
WR_H = """\
#ifndef WR_H
#define WR_H
#include <stdlib.h>
typedef struct wr { int n; } wr_t;
static inline wr_t *wr_open(const char *path)
{
    (void)path;
    return calloc(1, sizeof(wr_t));
}
static inline void wr_close(wr_t *w) { free(w); }
#endif
"""


def _handle_producer(proj: Path, order: str, *where: str) -> None:
    """A ``kind = "handle"`` module never enters the replay's manifest."""
    hdr = proj / "native/inc/demo/wr/wr.h"
    hdr.parent.mkdir(parents=True)
    hdr.write_text(WR_H, encoding="utf-8")
    toml = proj / "just-makeit.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8")
        + '\n[module.wr]\nkind = "handle"\nbacking = "wr"\n'
        + 'header = "demo/wr/wr.h"\ntype_name = "Writer"\n'
        + 'create_fn = "wr_open"\nclose_fn = "wr_close"\n'
        + 'capsule = "demo.wr"\n'
        + 'create_args = [{ name = "path", type = "path" }]\n',
        encoding="utf-8",
    )
    _ok(proj, "apply")
    _consumer(proj, "w:object:wr", *where)


def _hand_write(proj: Path, mod: str, *cores: str) -> None:
    """Make *mod* ``no_generate``, and wire it as its author must: jm keeps
    only the module's own ``add_subdirectory``, so its CMakeLists -- the
    author's now -- adds its objects' directories, and the root puts its
    cores in the project's C library."""
    toml = proj / f"modules/{mod}.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8").replace(
            f"[module.{mod}]\n",
            f"[module.{mod}]\nno_generate = true\n"
            'no_generate_reason = "hand"\n',
        ),
        encoding="utf-8",
    )
    cml = proj / f"native/src/{mod}/CMakeLists.txt"
    objects = [c.removesuffix("_core") for c in cores]
    cml.write_text(
        "".join(
            f"add_subdirectory(${{CMAKE_SOURCE_DIR}}/native/src/{o} {o})\n"
            for o in objects
            if o != mod
        )
        + cml.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    top = proj / "CMakeLists.txt"
    top.write_text(
        top.read_text(encoding="utf-8")
        + "".join(
            f"target_sources({lib} PRIVATE $<TARGET_OBJECTS:{core}>)\n"
            for lib in ("demo_lib", "demo_lib_static")
            for core in cores
        ),
        encoding="utf-8",
    )


def _no_generate_producer(proj: Path, order: str, *where: str) -> None:
    """A ``no_generate`` module's object is never replayed at all."""
    _ok(proj, "module", "gen")
    _ok(proj, "object", "src", "--module", "gen")
    _publish(proj, "src", "--module", "gen")
    _consumer(proj, "s:object:src", *where)
    _hand_write(proj, "gen", "gen_core", "src_core")


def _in_a_module(shape):
    return lambda proj, order: shape(proj, order, "--module", "dsp")


_BOTH = ("consumer_first", "producer_first")
_ONE = ("consumer_first",)

SHAPES = {
    "view-same-module": (_view_same_module, _BOTH),
    "view-other-module": (_view_other_module, _BOTH),
    "view-of-a-view-class": (_view_of_a_view_class, _BOTH),
    "module-object": (_module_object, _BOTH),
    "standalone-objects": (_standalone_objects, _BOTH),
    "standalone-over-module": (_standalone_over_module, _ONE),
    "handle-producer": (_handle_producer, _ONE),
    "no-generate-producer": (_no_generate_producer, _ONE),
    "handle-producer-in-module": (_in_a_module(_handle_producer), _ONE),
    "no-generate-producer-in-module": (
        _in_a_module(_no_generate_producer),
        _ONE,
    ),
}


@pytest.mark.parametrize(
    "shape, order",
    [(s, o) for s, (_f, orders) in SHAPES.items() for o in orders],
)
def test_apply_and_status_accept_what_the_verbs_accepted(
    tmp_path, shape, order
):
    proj = _new(tmp_path)
    SHAPES[shape][0](proj, order)
    _apply_and_check(proj)


@pytest.mark.parametrize(
    "ref, section",
    [
        ("src", {"src": {"properties": [{"name": "_c", "capsule": "c"}]}}),
        (
            "wr",
            {
                "module": {
                    "wr": {"kind": "handle", "backing": "wr", "capsule": "c"}
                }
            },
        ),
    ],
)
def test_a_replay_answers_a_reference_from_the_whole_manifest(ref, section):
    """Both halves of a reference, asked of a manifest without its
    producer: no generated file shows the import half today, since a stub's
    imports are rendered from the source manifest's own parameters."""
    whole = {"project": {"name": "demo"}, **section}
    part = {"project": {"name": "demo"}}
    want = (C.resolve_object_ref(whole, ref), C.object_ref_import(whole, ref))
    assert want[1].startswith("from .")
    with C.replay_manifest(whole):
        got = (C.resolve_object_ref(part, ref), C.object_ref_import(part, ref))
    assert got == want


def test_the_order_changes_nothing_generated(tmp_path):
    """Why neither order is refused: the generated C is the same."""
    seen = []
    for order in _BOTH:
        (tmp_path / order).mkdir()
        proj = _new(tmp_path / order)
        _view_same_module(proj, order)
        _apply_and_check(proj)
        seen.append(
            [
                (proj / rel).read_text(encoding="utf-8")
                for rel in (
                    "native/src/dsp/dsp_ext_fromsrc.c",
                    "native/inc/demo/lo/lo_core.h",
                    "native/src/lo/lo_core.c",
                )
            ]
        )
    assert seen[0] == seen[1]


def _run(proj: Path, *argv: str) -> None:
    r = subprocess.run(
        list(argv), cwd=proj, capture_output=True, text=True, timeout=900
    )
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-4000:])


def build(proj: Path) -> None:
    """Configure and build *proj*, its Python extensions included."""
    _run(proj, "cmake", "-S", ".", "-B", "build", PYTHON3_ARG)
    _run(proj, "cmake", "--build", "build", "--config", "Release", "-j", "4")


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
@pytest.mark.parametrize(
    "shape, order",
    [
        (s, o)
        for s, (_f, orders) in SHAPES.items()
        for o in orders
        # Built, and its class run, by the test below.
        if s != "view-same-module"
    ],
)
def test_every_accepted_shape_builds(tmp_path, shape, order):
    """What `apply` accepts compiles, as the verbs and the author's own
    wiring left it."""
    proj = _new(tmp_path)
    SHAPES[shape][0](proj, order)
    _apply_and_check(proj)
    build(proj)


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
@pytest.mark.parametrize("order", _BOTH)
def test_the_view_builds_and_takes_the_producer(tmp_path, order):
    """The issue's project compiled, and ``FromSrc(Src())`` run."""
    proj = _new(tmp_path)
    _view_same_module(proj, order)
    core = proj / "native/src/lo/lo_core.c"
    text, n = re.subn(
        r"(demo_lo_from_src\(demo_src_state_t \*s\)\n\{\n).*?\n\}\n",
        r"\1    (void)s;\n    return demo_lo_create(2.0);\n}\n",
        core.read_text(encoding="utf-8"),
        flags=re.S,
    )
    assert n == 1
    core.write_text(text, encoding="utf-8")
    _apply_and_check(proj)
    build(proj)
    _run(
        proj,
        sys.executable,
        "-c",
        "import sys; sys.path.insert(0, 'src')\n"
        "from demo.dsp import FromSrc, Src\n"
        "assert type(FromSrc(Src())).__name__ == 'FromSrc'",
    )
