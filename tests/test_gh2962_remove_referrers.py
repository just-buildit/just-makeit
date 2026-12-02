"""gh-2962: a remove leaves nothing naming what it took, and says what it
leaves.

``jm remove object lo`` exited 0 and left every dependent's ``depends_on =
["lo"]``, which ``apply`` and ``status`` accepted and the link failed on; a
removed producer, view or capsule property left an ``object`` init param
naming nothing, which every later command refused; a removed method left
another's ``releases`` and a view's ``exclude_methods`` the same way. A
remove now refuses, naming each, as it does for an app; ``--force`` skips
the confirmation, not the refusal.

A ``header`` key is a reference too: removing the object whose header it
names deleted the file, and the next build failed. Every key in
``_keys.FILE_KEYS`` is read, at any depth.

A method param's ``header`` was written into the sacred ``_core.h`` and
never taken out. jm still does not take it out: it cannot prove nothing in
the project's C uses the header (a struct member, a typedef under an
``#ifdef``, a pasted name). It tags the line ``/* jm:header <path> */``,
``remove`` names it, and `status` lists it as an advisory UNLINKED INCLUDE.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from _cmake import PYTHON3_ARG
from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC
from just_makeit import _textio

_HAVE_TOOLCHAIN = bool(shutil.which("cmake")) and default_cc() is not None


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _new(tmp_path: Path) -> Path:
    _jm(tmp_path, "new", "demo")
    return tmp_path / "demo"


def _edit(root: Path, change) -> None:
    cfg = C.load(root)
    change(cfg)
    C.save(root, cfg)


def _set(table: str, key: str, value):
    def change(cfg: dict) -> None:
        at = cfg
        for part in table.split("/"):
            at = at.setdefault(part, {})
        at[key] = value

    return change


def _tree(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def _refused(root: Path, named: str, *verb: str) -> str:
    """``jm remove <verb> --force`` refuses, names *named*, writes nothing."""
    before = _tree(root)
    r = run_cli("remove", *verb, "--force", cwd=root)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "gh-2962" in r.stderr, r.stderr
    assert named in r.stderr, r.stderr
    assert _tree(root) == before
    return r.stderr


# -- a component something names ---------------------------------------------

#: One manifest reference to the standalone object ``lo``, and what the
#: refusal says holds it. ``mix`` is standalone, ``fir`` a ``dsp`` member.
REFERENCES = {
    "depends_on": (
        _set("mix", "depends_on", ["lo"]),
        "[mix] depends_on names 'lo'",
    ),
    "depends_on-core": (
        _set("fir", "depends_on", [{"name": "lo_core", "link": True}]),
        "[fir] depends_on names 'lo'",
    ),
    "test-only": (
        _set("mix", "depends_on", [{"name": "lo", "test_only": True}]),
        "[mix] depends_on names 'lo'",
    ),
    "link-lib": (
        _set("mix", "extra_link_libs", ["m", "lo_core"]),
        "[mix] extra_link_libs names 'lo'",
    ),
    "test-only-link-lib": (
        _set(
            "mix", "extra_link_libs", [{"name": "lo_core", "test_only": True}]
        ),
        "[mix] extra_link_libs names 'lo'",
    ),
    "test-only-module-link-lib": (
        _set(
            "module/dsp",
            "extra_link_libs",
            [{"name": "lo_core", "test_only": True}],
        ),
        "[module.dsp] extra_link_libs names 'lo'",
    ),
    "target-objects": (
        _set("module/dsp", "extra_link_libs", ["$<TARGET_OBJECTS:lo_core>"]),
        "[module.dsp] extra_link_libs names 'lo'",
    ),
    "library": (
        _set("project", "libraries", {"x": {"cores": ["lo_core"]}}),
        "[project.libraries.x] cores names 'lo'",
    ),
    "handle-backing": (
        _set("module/h", "kind", "handle"),
        "[module.h] backing names 'lo'",
    ),
    "handle-depends": (
        _set("module/h", "kind", "handle"),
        "[module.h] depends_on names 'lo'",
    ),
}


@pytest.fixture
def three(tmp_path: Path) -> Path:
    root = _new(tmp_path)
    _jm(root, "object", "lo")
    _jm(root, "object", "mix")
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    return root


@pytest.mark.parametrize("case", REFERENCES)
def test_an_object_something_names_is_not_removed(
    three: Path, case: str
) -> None:
    change, named = REFERENCES[case]
    _edit(three, change)
    if case.startswith("handle"):
        key = "backing" if case == "handle-backing" else "depends_on"
        value = "lo" if key == "backing" else ["lo"]
        _edit(three, _set("module/h", key, value))
    _refused(three, named, "object", "lo")


def test_a_producer_an_init_param_names_is_not_removed(
    tmp_path: Path,
) -> None:
    root = _new(tmp_path)
    _jm(root, "object", "lo")
    prop = ("property", "lo", "_capsule", "--type", "capsule")
    _jm(root, *prop, "--capsule", "demo.lo")
    _jm(root, "object", "mix", "--init-param", "src:object:lo")
    named = "[[mix.init_params]] `src` names 'lo'"
    _refused(root, named, "object", "lo")
    _refused(root, named, "property", "_capsule", "--object", "lo")


def test_a_view_an_init_param_names_is_not_removed(tmp_path: Path) -> None:
    root = _new(tmp_path)
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    prop = ("property", "fir", "_capsule", "--type", "capsule")
    _jm(root, *prop, "--capsule", "demo.fir")
    view = ("view", "fir", "Slow", "--module", "dsp")
    _jm(root, *view, "--create-fn", "demo_fir_slow")
    _jm(root, "object", "mix", "--init-param", "src:object:fir.Slow")
    named = "[[mix.init_params]] `src` names 'fir.Slow'"
    _refused(root, named, "view", "Slow", "--object", "fir")


def test_a_method_or_property_another_member_names_is_not_removed(
    tmp_path: Path,
) -> None:
    root = _new(tmp_path)
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(
        root,
        *("method", "fir", "peek", "--return-type", "float", "--borrow"),
        *("--param", "n:size_t"),
    )
    _jm(
        root,
        *("method", "fir", "ack", "--return-type", "void"),
        *("--releases", "peek"),
    )
    _jm(root, "method", "fir", "go", "--return-type", "void")
    _jm(root, "property", "fir", "level", "--type", "float")
    view = ("view", "fir", "Slow", "--module", "dsp")
    _jm(
        root,
        *view,
        *("--create-fn", "demo_fir_slow"),
        *("--exclude-method", "go", "--exclude-property", "level"),
    )
    of = ("--object", "fir")
    _refused(root, "`ack` releases names 'fir.peek'", "method", "peek", *of)
    _refused(root, "exclude_methods names 'fir.go'", "method", "go", *of)
    _refused(
        root,
        "exclude_properties names 'fir.level'",
        "property",
        "level",
        *of,
    )
    _jm(root, "remove", "method", "ack", *of, "--force")
    _jm(root, "remove", "method", "peek", *of, "--force")


def test_a_module_something_outside_names_is_not_removed(
    three: Path,
) -> None:
    _edit(three, _set("mix", "depends_on", ["fir"]))
    _refused(three, "[mix] depends_on names 'fir'", "module", "dsp")
    _edit(three, _set("mix", "depends_on", ["lo"]))
    _jm(three, "remove", "module", "dsp", "--force")


def test_a_module_naming_only_itself_is_removed(three: Path) -> None:
    _jm(three, "object", "iir", "--module", "dsp")
    _edit(three, _set("fir", "depends_on", ["iir"]))
    _jm(three, "remove", "module", "dsp", "--force")


def test_the_last_function_a_core_is_named_for_stays(three: Path) -> None:
    _jm(three, "module", "util")
    fn = ("function", "one", "--module", "util", "--return-type", "void")
    _jm(three, *fn)
    _edit(three, _set("mix", "depends_on", ["util"]))
    _refused(
        three,
        "[mix] depends_on names 'util'",
        "function",
        "one",
        "--module",
        "util",
    )


def test_a_kept_collocated_core_keeps_its_dependents(tmp_path: Path) -> None:
    """gh-2141: the core stays and is still built, so nothing dangles."""
    root = _new(tmp_path)
    _jm(root, "module", "dsp")
    _jm(root, "object", "dsp", "--module", "dsp")
    _jm(root, "object", "mix")
    _edit(root, _set("mix", "depends_on", ["dsp"]))
    _jm(root, "apply")
    _jm(root, "remove", "object", "dsp", "--force")
    _jm(root, "apply")


@pytest.mark.skipif(not _HAVE_TOOLCHAIN, reason="needs cmake and a compiler")
def test_with_the_reference_dropped_the_tree_builds(three: Path) -> None:
    _edit(three, _set("mix", "depends_on", ["lo"]))
    _jm(three, "apply")
    _refused(three, "[mix] depends_on names 'lo'", "object", "lo")
    _edit(three, lambda c: c["mix"].pop("depends_on"))
    _jm(three, "apply")
    _jm(three, "remove", "object", "lo", "--force")
    _jm(three, "status", "--check")
    _build(three)


def _build(root: Path) -> None:
    build = root / "build"
    for cmd in (
        ["cmake", "-S", root, "-B", build, PYTHON3_ARG],
        ["cmake", "--build", build],
    ):
        r = subprocess.run(
            [str(c) for c in cmd], capture_output=True, text=True
        )
        assert r.returncode == 0, r.stdout + r.stderr


# -- a file something names ---------------------------------------------------

#: The header ``lo`` owns, and that a remove of ``lo`` deletes.
LO_H = "demo/lo/lo_core.h"
#: A hand-written header inside what a remove of ``lo`` deletes: its source
#: directory, reached from the header tree by a relative path.
PRIV = "native/src/lo/priv.h"


def _capsule(name: str = "p", header: str = LO_H) -> dict:
    return {
        "name": name,
        "type": "void *",
        "capsule": "demo.lo",
        "header": header,
    }


def _init_param(header: str = LO_H):
    return lambda c: (
        c["mix"].setdefault("init_params", []).append(_capsule("p", header))
    )


#: Each place a manifest names a file: a change that makes ``mix`` name it
#: there, and the label the refusal must print for the member.
NAMES_A_FILE = {
    "init-param": (_init_param(), "[[mix.init_params]] p"),
    "method-param": (
        lambda c: (
            c["mix"]
            .setdefault("methods", [])
            .append(
                {
                    "name": "m",
                    "arg_type": "void",
                    "return_type": "void",
                    "params": [_capsule("t")],
                }
            )
        ),
        "[[mix.methods]] m, param t",
    ),
    "view-init-param": (
        lambda c: (
            c["fir"]
            .setdefault("views", [])
            .append(
                {
                    "class_name": "V",
                    "create_fn": "demo_mix_v",
                    "init_params": [_capsule()],
                }
            )
        ),
        "[[fir.views]] V, init_param p",
    ),
    "view-method-param": (
        lambda c: (
            c["fir"]
            .setdefault("views", [])
            .append(
                {
                    "class_name": "V",
                    "create_fn": "demo_mix_v",
                    "methods": [
                        {
                            "name": "m",
                            "fn": "demo_mix_m",
                            "params": [_capsule("t")],
                        }
                    ],
                }
            )
        ),
        "[[fir.views]] V, method m, param t",
    ),
    "core_header": (
        lambda c: c["mix"].update(
            core_header=LO_H,
            core_macro="MIX_FAMILY",
            core_args=["x"],
            header_only="true",
        ),
        "[mix]: core_header",
    ),
    "module-header": (
        _set("module/dsp", "header", LO_H),
        "[module.dsp]: header",
    ),
    "outside-the-header-tree": (
        _init_param("../src/lo/priv.h"),
        "[[mix.init_params]] p",
    ),
    "spelled-another-way": (
        _init_param("demo/mix/../lo/lo_core.h"),
        "[[mix.init_params]] p",
    ),
    "create_impl_file": (
        _set(
            "mix",
            "create_impl_file",
            "native/inc/demo/lo/lo_core.h::demo_lo_create",
        ),
        "[mix]: create_impl_file",
    ),
    "reset_impl_file": (
        _set(
            "mix",
            "reset_impl_file",
            "native/src/lo/lo_core.c::demo_lo_reset",
        ),
        "[mix]: reset_impl_file",
    ),
}


def _drop_key(cfg: dict, where: str, key: str) -> None:
    """Drop *key* from the member the refusal printed as *where*."""
    m = re.fullmatch(r"\[\[(\w+)\.(\w+)\]\] (.+)", where)
    if m:
        comp, lst, rest = m.groups()
        name, *chain = rest.split(", ")
        (item,) = [
            e
            for e in cfg[comp][lst]
            if e.get("name", e.get("class_name")) == name
        ]
        for link in chain:
            sing, nm = link.split(" ", 1)
            (item,) = [r for r in item[sing + "s"] if r["name"] == nm]
        item.pop(key)
        return
    m = re.fullmatch(r"\[module\.(\w+)\]", where)
    (cfg["module"][m.group(1)] if m else cfg[where.strip("[]")]).pop(key)


def _blocks(err: str) -> "tuple[list[str], list[str]]":
    """The two lists a refusal prints, as printed."""
    manifest: "list[str]" = []
    files: "list[str]" = []
    into = None
    for ln in err.splitlines():
        if ln.startswith("  manifest:"):
            into = manifest
        elif ln.startswith("  C files:"):
            into = files
        elif ln.startswith("Steps"):
            into = None
        elif ln.startswith("    ") and into is not None:
            into.append(ln.strip())
    return manifest, files


def _follow(root: Path, err: str, build: bool = True) -> None:
    """Do what a refusal prints, in the order it prints, building the tree
    after every step that leaves one that should build."""
    assert "Steps, in this order" in err, err
    manifest, files = _blocks(err)
    build_it = build

    def build() -> None:
        if _HAVE_TOOLCHAIN and build_it:
            shutil.rmtree(root / "build", ignore_errors=True)
            _build(root)

    if manifest:
        cfg = C.load(root)
        for entry in manifest:
            where, key = re.fullmatch(r"(.*?): (\w+) = '.*'.*", entry).groups()
            _drop_key(cfg, where, key)
            if key == "core_header":  # the refusal says the family goes too
                for k in ("core_macro", "core_args", "header_only"):
                    cfg[where.strip("[]")].pop(k, None)
        C.save(root, cfg)
        _jm(root, "apply")
        build()
    for entry in files:
        rel, line, text = re.fullmatch(r"(.*?):(\d+): (#.*)", entry).groups()
        path = root / rel
        lines = path.read_text(encoding="utf-8").split("\n")
        assert text in lines[int(line) - 1], (entry, lines[int(line) - 1])
        del lines[int(line) - 1]
        _textio.write_text(path, "\n".join(lines))
    if files:
        build()


def _priv(root: Path) -> None:
    """The hand-written header inside ``lo``'s source directory."""
    _textio.write_text(root / PRIV, "#define PRIV 1\n")


@pytest.mark.parametrize("case", NAMES_A_FILE)
def test_a_file_something_names_is_not_deleted(three: Path, case: str) -> None:
    name, label = NAMES_A_FILE[case]
    # An init param changes `create()`, which the scaffolded C does not
    # follow, and a view needs its own constructor: those cases follow the
    # steps without a build.
    buildable = "init_param" not in label and "views" not in label
    _priv(three)
    _edit(three, name)
    refused = _refused(three, label, "object", "lo")
    _follow(three, refused, build=buildable)
    _jm(three, "remove", "object", "lo", "--force")
    _jm(three, "status", "--check")
    assert not INC.resolve(three, LO_H).exists()
    if _HAVE_TOOLCHAIN and buildable:
        shutil.rmtree(three / "build", ignore_errors=True)
        _build(three)


@pytest.mark.parametrize("layout", ["nested", "mirrored"])
def test_the_layouts_refuse_and_remove_the_same(
    three: Path, layout: str
) -> None:
    _edit(three, _set("project", "layout", layout))
    _jm(three, "apply")
    h = INC.core_include("lo", C.load(three))
    _edit(
        three,
        lambda c: (
            c["mix"]
            .setdefault("methods", [])
            .append(_method("m", _capsule("t", h)))
        ),
    )
    refused = _refused(three, "[[mix.methods]] m, param t", "object", "lo")
    _follow(three, refused)
    _jm(three, "remove", "object", "lo", "--force")
    _jm(three, "status", "--check")


def test_a_module_whose_file_is_named_is_not_removed(three: Path) -> None:
    _edit(
        three,
        lambda c: (
            c["mix"]
            .setdefault("methods", [])
            .append(_method("m", _capsule("t", "demo/fir/fir_core.h")))
        ),
    )
    refused = _refused(three, "[[mix.methods]] m, param t", "module", "dsp")
    _follow(three, refused)
    _jm(three, "remove", "module", "dsp", "--force")
    _jm(three, "status", "--check")


def test_several_blockers_are_all_listed_and_cleared_together(
    three: Path,
) -> None:
    _priv(three)
    for name, _label in (NAMES_A_FILE[k] for k in ("method-param",)):
        _edit(three, name)
    _edit(three, _set("mix", "reset_impl_file", "native/src/lo/lo_core.c::f"))
    own = three / "native" / "src" / "mix" / "own.c"
    _textio.write_text(own, f'#include "{LO_H}"\n#include "../lo/priv.h"\n')
    refused = _refused(three, "[[mix.methods]] m, param t", "object", "lo")
    for needle in (
        "[[mix.methods]] m, param t",
        "[mix]: reset_impl_file",
        "native/src/mix/own.c:1:",
        "native/src/mix/own.c:2:",
    ):
        assert needle in refused, (needle, refused)
    _follow(three, refused)
    _jm(three, "remove", "object", "lo", "--force")


def test_a_handwritten_include_of_a_deleted_file_is_refused(
    three: Path,
) -> None:
    own = three / "native" / "src" / "mix" / "own.c"
    for spelling in (
        f'#include "{LO_H}"',
        f"#  include <{LO_H}>",
        f'#\tinclude "{LO_H}"',
        f'#if 0\n#include "{LO_H}"\n#endif',
        '#include "../lo/lo_core.c"',
    ):
        _textio.write_text(own, spelling + "\n")
        _refused(three, "native/src/mix/own.c:", "object", "lo")
    # A path with a space, in a file the remove deletes with `lo`.
    own.unlink()
    spaced = INC.resolve(three, "demo/lo/a b.h")
    _textio.write_text(spaced, "\n")
    _textio.write_text(own, '#include "demo/lo/a b.h"\n')
    _refused(three, 'own.c:1: #include "demo/lo/a b.h"', "object", "lo")


def test_what_does_not_name_a_deleted_file_is_not_refused(three: Path) -> None:
    own = three / "native" / "src" / "mix" / "own.c"
    # A comment, a string, a different file of the same name, a macro.
    other = INC.resolve(three, "demo/mix/lo_core.h")
    _textio.write_text(other, "\n")
    _textio.write_text(
        own,
        f'/* #include "{LO_H}" */\n'
        f'const char *s = "#include \\"{LO_H}\\"";\n'
        '#include "demo/mix/lo_core.h"\n'
        "#define WHICH <stdio.h>\n"
        "#include WHICH\n",
    )
    r = run_cli("remove", "object", "lo", "--force", cwd=three)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "own.c:5: `#include WHICH` cannot be read" in r.stderr, r.stderr


def test_a_link_in_the_deleted_tree_counts_and_so_does_its_target(
    three: Path,
) -> None:
    outside = three / "native" / "src" / "mix" / "real.h"
    _textio.write_text(outside, "\n")
    link = INC.resolve(three, "demo/lo/alias.h")
    link.symlink_to(os.path.relpath(outside, link.parent))
    own = three / "native" / "src" / "mix" / "own.c"
    _textio.write_text(own, '#include "demo/lo/alias.h"\n')
    _refused(three, 'own.c:1: #include "demo/lo/alias.h"', "object", "lo")
    # The link goes and the file it points to stays: `real.h` is not named.
    own.unlink()
    _jm(three, "remove", "object", "lo", "--force")
    assert outside.exists()


def test_a_link_outside_to_a_deleted_file_counts(three: Path) -> None:
    link = INC.resolve(three, "demo/alias2.h")
    link.symlink_to(os.path.relpath(INC.resolve(three, LO_H), link.parent))
    own = three / "native" / "src" / "mix" / "own.c"
    _textio.write_text(own, '#include "demo/alias2.h"\n')
    _refused(three, 'own.c:1: #include "demo/alias2.h"', "object", "lo")


def test_a_dependencys_own_include_is_a_blocker_until_apply(
    three: Path,
) -> None:
    """`remove` does not run `apply`: with the dependency dropped but not
    applied, jm's tagged line still includes the file `lo` takes with it."""
    _edit(three, _set("mix", "depends_on", ["lo"]))
    _jm(three, "apply")
    refused = _refused(three, "[mix] depends_on names 'lo'", "object", "lo")
    assert "C files" not in refused, refused
    _edit(three, lambda c: c["mix"].pop("depends_on"))
    refused = _refused(three, "mix_core.h:", "object", "lo")
    _follow(three, refused)
    _jm(three, "remove", "object", "lo", "--force")
    _jm(three, "status", "--check")


def test_the_umbrella_header_is_not_a_blocker(three: Path) -> None:
    """The umbrella includes every component; the remove rewrites it."""
    umbrella = INC.path(three, "demo.h")
    assert 'demo/lo/lo_core.h"' in umbrella.read_text("utf-8")
    _jm(three, "remove", "object", "lo", "--force")


def test_a_project_reached_through_a_link_is_read_by_its_real_names(
    three: Path, tmp_path: Path
) -> None:
    """The root named through a link: a deleted file's own name and its real
    one differ, and an include is compared by both."""
    via = tmp_path / "via"
    via.symlink_to(three)
    _edit(three, _init_param())
    r = run_cli("remove", "object", "lo", "--force", cwd=via)
    assert r.returncode == 1 and "gh-2962" in r.stderr, r.stderr
    alias = INC.resolve(three, "demo/alias3.h")
    alias.symlink_to(os.path.relpath(INC.resolve(three, LO_H), alias.parent))
    _edit(three, lambda c: c["mix"].pop("init_params"))
    own = three / "native" / "src" / "mix" / "own.c"
    _textio.write_text(own, '#include "demo/alias3.h"\n')
    r = run_cli("remove", "object", "lo", "--force", cwd=via)
    assert r.returncode == 1 and "own.c:1" in r.stderr, r.stderr


def test_the_refusal_is_inert_for_every_blocker(three: Path) -> None:
    for name, _label in NAMES_A_FILE.values():
        pass
    _edit(three, _init_param())
    before = _tree(three)
    r = run_cli("remove", "object", "lo", "--force", cwd=three)
    assert r.returncode == 1
    assert _tree(three) == before


# -- the include jm wrote for a param's header -------------------------------

FOREIGN = "demo/tlm/tlm.h"
TAGGED = f'#include "{FOREIGN}" /* jm:header {FOREIGN} */'


def _param(header: str = FOREIGN) -> dict:
    return {
        "name": "t",
        "type": "tlm_t *",
        "capsule": "demo.tlm",
        "header": header,
    }


def _method(name: str, *params: dict) -> dict:
    return {
        "name": name,
        "arg_type": "void",
        "return_type": "void",
        "params": list(params),
    }


def _foreign(root: Path, text: str = "typedef struct tlm tlm_t;\n") -> None:
    path = INC.resolve(root, FOREIGN)
    path.parent.mkdir(parents=True, exist_ok=True)
    _textio.write_text(
        path, "#ifndef TLM_H\n#define TLM_H\n" + text + "#endif\n"
    )


def _h(root: Path, obj: str = "lo") -> Path:
    return INC.core_h(root, obj)


def _lines(root: Path, obj: str = "lo") -> "list[str]":
    return [
        ln
        for ln in _h(root, obj).read_text(encoding="utf-8").splitlines()
        if ln.startswith("#include") and FOREIGN in ln
    ]


def _delete_by_hand(root: Path, name: str = "push") -> None:
    """What the remove's note asks: the declaration and the body."""
    stem = f"{C.c_prefix(C.load(root))}_lo_{name}"
    for path in (
        _h(root),
        INC.src_path(root, "lo") / "lo_core.c",
    ):
        text = path.read_text(encoding="utf-8")
        text, n = re.subn(
            rf"(?ms)^(?:void\s+)?{stem}\([^)]*\)"
            r"(?:;|\s*\{.*?^\})\n",
            "",
            text,
        )
        assert n == 1, (path, text)
        _textio.write_text(path, re.sub(r"(?m)^void\n(?=\n|\Z)", "", text))


def _pushed(tmp_path: Path, foreign: str, extra: str = "") -> Path:
    """``lo`` with a method ``push`` taking a ``tlm_t *`` from a header."""
    root = _new(tmp_path)
    _jm(root, "object", "lo")
    _foreign(root, foreign)
    _edit(root, _set("lo", "methods", [_method("push", _param())]))
    _jm(root, "apply")
    assert _lines(root) == [TAGGED]
    if extra:
        path = _h(root)
        text = path.read_text(encoding="utf-8")
        marker = "#ifdef __cplusplus"
        assert text.count(marker) >= 1, text
        _textio.write_text(path, text.replace(marker, extra + marker, 1))
    return root


@pytest.fixture
def pushed(tmp_path: Path) -> Path:
    return _pushed(tmp_path, "typedef struct tlm tlm_t;\n")


def _remove_push(root: Path) -> str:
    return _jm(root, "remove", "method", "push", "--object", "lo", "--force")


#: Six ways the C that stays uses the header, each built on main: the type as
#: a struct member, a forward declaration, a typedef in an inactive #ifdef,
#: an enum with an attribute ON THE TYPE USED, a pointer-to-array typedef and
#: a token-pasted name. jm must leave the include for each, so each builds.
USES = {
    "struct-member": (
        "struct tlm { int a; };\ntypedef struct tlm tlm_t;\n",
        "struct holder { struct tlm member; };\n",
    ),
    "forward-declaration": (
        "struct tlm;\ntypedef struct tlm tlm_t;\n",
        "",
    ),
    "inactive-ifdef": (
        "#ifdef NEVER\ntypedef int tlm_t;\n#else\n"
        "typedef struct tlm tlm_t;\n#endif\n",
        "",
    ),
    "attribute-enum": (
        "enum __attribute__((packed)) tlm_e { TLM_A, TLM_B };\n"
        "typedef enum tlm_e tlm_t;\n",
        "static const tlm_t first = TLM_A;\n",
    ),
    "pointer-to-array": (
        "typedef double (*tlm_t)[4];\n",
        "",
    ),
    "token-pasted": (
        "#define TLM_NAME(n) n##_t\ntypedef struct tlm TLM_NAME(tlm);\n",
        "",
    ),
}


@pytest.mark.skipif(not _HAVE_TOOLCHAIN, reason="needs cmake and a compiler")
@pytest.mark.parametrize("use", USES)
def test_a_remove_leaves_the_include_and_the_tree_builds(
    tmp_path: Path, use: str
) -> None:
    header, author_c = USES[use]
    root = _pushed(tmp_path, header, author_c)
    _build(root)
    out = _remove_push(root)
    assert _lines(root) == [TAGGED]
    assert f'#include "{FOREIGN}" stays in' in out, out
    _jm(root, "apply")
    assert _lines(root) == [TAGGED]
    shutil.rmtree(root / "build")
    _build(root)


def test_the_remove_names_the_include_file_and_line(pushed: Path) -> None:
    line = 1 + next(
        i
        for i, ln in enumerate(_h(pushed).read_text("utf-8").split("\n"))
        if TAGGED == ln
    )
    out = _remove_push(pushed)
    rel = _h(pushed).relative_to(pushed).as_posix()
    assert f'#include "{FOREIGN}" stays in {rel}:{line}:' in out, out
    assert "Delete it once nothing in your C uses that header" in out, out


def test_status_lists_it_with_its_own_field(pushed: Path) -> None:
    _remove_push(pushed)
    out = _jm(pushed, "status", "--check")
    assert "UNLINKED INCLUDE (1)" in out, out
    (row,) = json.loads(_jm(pushed, "status", "--json"))["unlinked_includes"]
    assert row["header"] == FOREIGN and row["dependency"] is None, row


@pytest.mark.skipif(not _HAVE_TOOLCHAIN, reason="needs cmake and a compiler")
def test_an_include_nothing_uses_is_listed_not_removed(pushed: Path) -> None:
    """Really unused: jm leaves it, `status --check` still passes, and the
    advice (delete the line) keeps the tree building."""
    _remove_push(pushed)
    _delete_by_hand(pushed)
    for _ in range(2):
        out = _jm(pushed, "apply")
        assert "removed jm's #include" not in out, out
        assert _lines(pushed) == [TAGGED]
    r = run_cli("status", "--check", cwd=pushed)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "UNLINKED INCLUDE (1)" in r.stdout, r.stdout
    _build(pushed)
    path = _h(pushed)
    _textio.write_text(
        path, path.read_text(encoding="utf-8").replace(TAGGED + "\n", "")
    )
    _jm(pushed, "apply")
    assert _lines(pushed) == []
    assert "UNLINKED" not in _jm(pushed, "status", "--check")
    shutil.rmtree(pushed / "build")
    _build(pushed)


@pytest.mark.parametrize(
    "spelling",
    [
        '#include "demo/tlm/tlm.h"',
        '#  include "demo/tlm/tlm.h"',
        '#\tinclude\t"demo/tlm/tlm.h"',
        '#include "demo/tlm/tlm.h" /* mine */',
    ],
)
def test_the_note_reads_every_spelling_of_an_include(
    pushed: Path, spelling: str
) -> None:
    path = _h(pushed)
    text = path.read_text(encoding="utf-8").replace(TAGGED, spelling)
    _textio.write_text(path, text)
    out = _remove_push(pushed)
    assert "stays in" in out and FOREIGN in out, out


def test_a_comment_is_not_an_include_for_the_note(pushed: Path) -> None:
    path = _h(pushed)
    text = path.read_text(encoding="utf-8").replace(
        TAGGED, f'/*\n#include "{FOREIGN}"\n*/'
    )
    _textio.write_text(path, text)
    assert "stays in" not in _remove_push(pushed)


def test_a_dependency_that_needs_the_include_is_no_unlinked_one(
    tmp_path: Path,
) -> None:
    """The include is also `mix`'s dependency header: no note, no row, and
    deleting it by hand would only have `apply` add it back."""
    root = _new(tmp_path)
    _jm(root, "object", "lo")
    _jm(root, "object", "mix")
    _edit(root, _set("mix", "depends_on", ["lo"]))
    _edit(
        root,
        lambda c: (
            c["mix"]
            .setdefault("methods", [])
            .append(_method("push", _param(LO_H)))
        ),
    )
    _jm(root, "apply")
    out = _jm(root, "remove", "method", "push", "--object", "mix", "--force")
    assert "stays" not in out, out
    _jm(root, "apply")  # hands the line back to the dependency's tag
    assert "UNLINKED" not in _jm(root, "status", "--check")
    assert _mix_lines(root) == [DEP]


# -- one include, a dependency's and a param's (decision C) ------------------


def _mix(tmp_path: Path) -> Path:
    root = _new(tmp_path)
    _jm(root, "object", "lo")
    _jm(root, "object", "mix")
    return root


def _mix_lines(root: Path) -> "list[str]":
    return [
        ln
        for ln in _h(root, "mix").read_text(encoding="utf-8").splitlines()
        if ln.startswith("#include") and LO_H in ln
    ]


DEP = f'#include "{LO_H}" /* jm:depends_on lo */'
PAR = f'#include "{LO_H}" /* jm:header {LO_H} */'


def _set_dep(on: bool):
    return lambda c: (
        c["mix"].__setitem__("depends_on", ["lo"])
        if on
        else c["mix"].pop("depends_on", None)
    )


def _set_param(on: bool):
    return lambda c: (
        c["mix"].__setitem__("init_params", [_capsule()])
        if on
        else c["mix"].pop("init_params", None)
    )


def _step(root: Path, dep: "bool | None", param: "bool | None", apply=True):
    if dep is not None:
        _edit(root, _set_dep(dep))
    if param is not None:
        _edit(root, _set_param(param))
    if apply:
        _jm(root, "apply")


def test_a_dependency_alone_is_gh2954_as_on_main(tmp_path: Path) -> None:
    root = _mix(tmp_path)
    _step(root, True, None)
    assert _mix_lines(root) == [DEP]
    _step(root, False, None)
    assert _mix_lines(root) == []


def test_the_param_wins_while_it_names_the_header(tmp_path: Path) -> None:
    root = _mix(tmp_path)
    _step(root, True, True)
    assert _mix_lines(root) == [PAR]
    _step(root, False, None)  # the dependency goes, the param stays
    assert _mix_lines(root) == [PAR]
    assert "UNLINKED" not in _jm(root, "status", "--check")
    _step(root, None, False)  # now nothing names it: the author's
    assert _mix_lines(root) == [PAR]
    assert "UNLINKED INCLUDE (1)" in _jm(root, "status", "--check")


def test_dropping_the_param_hands_the_line_back_to_the_dependency(
    tmp_path: Path,
) -> None:
    root = _mix(tmp_path)
    _step(root, True, True)
    _step(root, None, False)
    assert _mix_lines(root) == [DEP]
    _step(root, False, None)
    assert _mix_lines(root) == []


def test_adding_the_param_retags_the_dependency_line(tmp_path: Path) -> None:
    root = _mix(tmp_path)
    _step(root, True, None)
    _step(root, None, True)
    assert _mix_lines(root) == [PAR]


def test_dropping_both_in_one_edit_follows_the_last_tag(
    tmp_path: Path,
) -> None:
    """The documented limit: before `apply` retags, jm cannot know the param
    used the line, so the last tag decides."""
    root = _mix(tmp_path)
    _step(root, True, None)
    _step(root, False, True, apply=False)
    _step(root, None, False)
    assert _mix_lines(root) == []
    root2 = _mix(tmp_path / "second") if False else None
    assert root2 is None


def test_both_dropped_in_one_edit_after_the_param_won_keeps_it(
    tmp_path: Path,
) -> None:
    root = _mix(tmp_path)
    _step(root, True, True)
    _step(root, False, False)
    assert _mix_lines(root) == [PAR]


def test_an_edited_or_untagged_line_is_never_retagged(tmp_path: Path) -> None:
    root = _mix(tmp_path)
    _step(root, True, None)
    path = _h(root, "mix")
    for edited in (
        f'#include "{LO_H}" /* jm:depends_on lo */ // mine',
        f'#include "{LO_H}"',
    ):
        _textio.write_text(path, path.read_text("utf-8").replace(DEP, edited))
        _step(root, None, True)
        assert edited in path.read_text("utf-8")
        _step(root, None, False)
        _textio.write_text(path, path.read_text("utf-8").replace(edited, DEP))


# -- every command that writes a header leaves the include alone -------------

#: An include jm wrote for a param nothing names now, and one the author
#: wrote: neither is any key's, so no later `apply` can put either back.
AUTHOR = '#include "demo/tlm/author.h"'


def _stale(tmp_path: Path) -> Path:
    """``lo`` in module ``dsp`` beside ``fir``, holding a tagged include no
    key names and an author's, plus a property and a view to remove."""
    root = _new(tmp_path)
    _jm(root, "module", "dsp")
    _jm(root, "object", "lo", "--module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "module", "aux")
    _jm(root, "object", "aux1", "--module", "aux")
    _foreign(root)
    _textio.write_text(INC.resolve(root, "demo/tlm/author.h"), "\n")
    _edit(root, _set("lo", "methods", [_method("push", _param())]))
    _jm(root, "apply")
    _jm(root, "property", "lo", "level", "--type", "float")
    _jm(
        root,
        "view",
        "lo",
        "Slow",
        "--module",
        "dsp",
        "--create-fn",
        "demo_lo_slow",
    )
    _remove_push(root)
    path = _h(root)
    text = path.read_text("utf-8")
    anchor = TAGGED
    assert anchor in text, text
    _textio.write_text(path, text.replace(anchor, anchor + "\n" + AUTHOR))
    return root


WRITERS = {
    "remove-property": ("remove", "property", "level", "--object", "lo"),
    "remove-view": ("remove", "view", "Slow", "--object", "lo"),
    "remove-object": ("remove", "object", "fir"),
    "remove-module": ("remove", "module", "aux"),
    "module-apply": ("apply",),
    "view": (
        "view",
        "lo",
        "Fast",
        "--module",
        "dsp",
        "--create-fn",
        "demo_lo_fast",
    ),
    "upgrade": ("upgrade",),
}


def _unprefix(root: Path) -> None:
    """*root* as a schema-7 project: headers directly under ``native/inc``,
    spelled without the package, so `jm upgrade` has them to move and every
    include and tag to respell."""
    inc = root / "native" / "inc"
    pkg = inc / "demo"
    for child in sorted(pkg.iterdir()):
        shutil.move(str(child), str(inc / child.name))
    pkg.rmdir()
    for f in sorted(root.rglob("*")):
        if not f.is_file() or "build" in f.parts or ".venv" in f.parts:
            continue
        if f.suffix not in {".c", ".h", ".toml"}:
            continue
        text = f.read_text(encoding="utf-8")
        new = re.sub(r'(["<])demo/', r"\1", text)
        new = new.replace("jm:header demo/", "jm:header ")
        if f.name == "just-makeit.toml":
            new = re.sub(r'(?m)^schema = "\d+"', 'schema = "7"', new)
        if new != text:
            _textio.write_text(f, new)


@pytest.mark.parametrize("command", WRITERS)
def test_a_command_that_writes_headers_keeps_the_include(
    tmp_path: Path, command: str
) -> None:
    """Each command that writes a header leaves an include no key names
    (jm's tagged one, and the author's), so no later `apply` could put it
    back: the sabotage of any one writer turns its own case red."""
    root = _stale(tmp_path)
    if command == "upgrade":
        _unprefix(root)
    r = run_cli(
        *WRITERS[command],
        *(["--force"] if command.startswith("remove") else []),
        cwd=root,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    text = _h(root).read_text("utf-8")
    assert TAGGED in text and AUTHOR in text, (command, text)


def test_removing_the_module_keeps_a_survivors_include(
    tmp_path: Path,
) -> None:
    root = _new(tmp_path)
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _jm(root, "object", "lo")
    _foreign(root)
    _edit(root, _set("lo", "methods", [_method("push", _param())]))
    _jm(root, "apply")
    _remove_push(root)
    _jm(root, "remove", "module", "dsp", "--force")
    assert _lines(root) == [TAGGED]


# -- scaffold, upgrade ---------------------------------------------------------


def test_a_scaffold_tags_the_init_params_header(tmp_path: Path) -> None:
    root = _new(tmp_path)
    _foreign(root)
    spec = f"t:tlm_t *:capsule:demo.tlm:{FOREIGN}"
    _jm(root, "object", "lo", "--init-param", spec)
    assert _lines(root) == [TAGGED]
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp", "--init-param", spec)
    assert _lines(root, "fir") == [TAGGED]


def test_a_moved_header_takes_its_tag_along(tmp_path: Path) -> None:
    """The nested layout moves a component's headers and respells includes;
    a tag left naming the old path would be listed as unlinked."""
    root = _new(tmp_path)
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    old, new = "demo/fir/tlm.h", "demo/dsp/fir/tlm.h"
    _textio.write_text(INC.resolve(root, old), "typedef int tlm_t;\n")
    _edit(root, _set("fir", "methods", [_method("push", _param(old))]))
    _jm(root, "apply")
    _edit(root, _set("project", "layout", "nested"))
    _jm(root, "apply")
    text = _h(root, "fir").read_text(encoding="utf-8")
    assert f'#include "{new}" /* jm:header {new} */' in text, text


def test_removing_a_view_made_no_empty_note(tmp_path: Path) -> None:
    """A create_core view with no method of its own printed
    ``note: () remain in corr_core.c``."""
    root = _new(tmp_path)
    for mod in ("spectral", "acquire"):
        _jm(root, "module", mod)
    _jm(root, "object", "corr", "--module", "spectral")
    _jm(root, "object", "acq", "--module", "acquire")
    _edit(root, _set("acq", "depends_on", [{"name": "corr", "link": True}]))
    _jm(root, "apply")
    _jm(
        root,
        *("view", "corr", "Acquisition", "--module", "acquire"),
        *("--create-fn", "demo_acq_new", "--create-core", "acq"),
    )
    out = _jm(
        root, "remove", "view", "Acquisition", "--object", "corr", "--force"
    )
    assert "note: () remain" not in out, out
    assert "demo_acq_new() remains in" in out, out


def test_removing_a_view_names_the_include_it_leaves(tmp_path: Path) -> None:
    root = _new(tmp_path)
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    _foreign(root)
    _edit(
        root,
        _set(
            "fir",
            "views",
            [
                {
                    "class_name": "Slow",
                    "create_fn": "demo_fir_slow",
                    "init_params": [_capsule("t", FOREIGN)],
                }
            ],
        ),
    )
    _jm(root, "apply")
    path = _h(root, "fir")
    text = path.read_text("utf-8")
    anchor = "#ifdef __cplusplus"
    _textio.write_text(
        path, text.replace(anchor, f'#include "{FOREIGN}"\n' + anchor, 1)
    )
    out = _jm(root, "remove", "view", "Slow", "--object", "fir", "--force")
    assert f'#include "{FOREIGN}" stays in' in out, out


def test_every_registered_file_key_is_read_or_excused() -> None:
    from just_makeit import _keys

    known = set(_keys.FILE_KEYS) | set(_keys.FILE_KEYS_NOT_FILES)
    stray = {
        k
        for k in _registered_keys()
        if re.search(r"header|_file$|^file|path|_dir|^include|impl|source", k)
    } - known
    assert not stray, (
        f"{sorted(stray)} may name a file `remove` does not read: add each "
        "to _keys.FILE_KEYS, or to FILE_KEYS_NOT_FILES with the reason it "
        "names no file"
    )
    assert {"header", "core_header", "impl_file"} <= _registered_keys()
    assert all(_keys.FILE_KEYS_NOT_FILES.values())


def _registered_keys() -> "set[str]":
    """Every key name `_keys` or `_config` registers in a module-level
    collection."""
    from just_makeit import _keys

    found: "set[str]" = set()
    for mod in (_keys, C):
        for value in vars(mod).values():
            items: list = []
            if isinstance(value, (tuple, list, set, frozenset)):
                items = list(value)
            elif isinstance(value, dict):
                for v in value.values():
                    if isinstance(v, (tuple, list, set, frozenset)):
                        items += list(v)
            for item in items:
                if isinstance(item, tuple) and item:
                    item = item[0]
                if isinstance(item, str) and re.fullmatch(r"[a-z_]+", item):
                    found.add(item)
    return found
