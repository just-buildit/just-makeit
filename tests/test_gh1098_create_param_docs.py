"""gh-1098: the `create()` Doxygen kept describing the OLD signature.

jm injects the `create()` declaration into the sacred `_core.h` and refreshes
it whenever the manifest changes. It never touched the comment above it, so
adding an `init_param` to an existing object left the header documenting
`@param gain` — a parameter no longer taken — and documenting none of the ones
now taken.

That is not cosmetic. jm already renders the right text: `create_param_docs` is
built beside `create_params` from the same chain and carries the per-kind
contract prose — an array's length parameter, a nullable capsule's `May be
NULL (Python: None)` (gh-805 §H put it there so the author reads it where they
write the body that has to honour it), a required scalar's `(required)`. It
reached the header at scaffold time only.

It is also the one part of the declaration `jm status --check` cannot see:
gh-1076's CTOR check compares the parameter *list* and passes while the block
above it is wrong.

**Prose is never rewritten**, and that is the design rather than a limitation.
`_init._inject_decls_into_core_h` states the rule this had to respect — "a
refreshed signature replaces the prototype line alone, leaving whatever
documentation is already above it untouched, so re-running a command never
re-stamps a skeleton over authored prose" — and the header's `@brief` is read
back as the Python class docstring (`_docstring.authored_class_brief`). So
only the `@param` SET is reconciled: names that survive keep their
descriptions byte-for-byte, new names arrive **bare** for the author to fill
(`scaffold_doc_block`'s rule, for its reasons), and names that are gone go.
"""

# gh-1591: this file's hand-written C and expectations spell jm's bare
# derived names, so its projects opt out of the prefix `jm new` now
# defaults to; the default is gated by tests/test_gh1591_*.py.

from __future__ import annotations
from _jminc import INC_ROOT  # noqa: E402

import contextlib
import io
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from just_makeit._docstring import reconcile_param_docs  # noqa: E402
from just_makeit._init import _reconcile_decl_doc  # noqa: E402
from just_makeit._new import run as new_run  # noqa: E402
from just_makeit._object import run as object_run  # noqa: E402


def _quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def _apply(root: Path):
    return __import__("just_makeit._apply", fromlist=["run"]).run(root)


FRAG = (
    '\n[[obj.init_params]]\nname = "ref"\ntype = "float _Complex[][]"\n'
    '\n[[obj.init_params]]\nname = "dwell"\ntype = "size_t"\n'
    'default = "16"\n'
)


def _project(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    _quiet(new_run, name, root, c_prefix=None)
    _quiet(
        object_run,
        root,
        "obj",
        module=None,
        arg_type="float",
        return_type="float",
        state_vars=[("gain", "float", "0.0f")],
    )
    man = root / "objects" / "obj.toml"
    if not man.exists():
        man = root / "just-makeit.toml"
    man.write_text(man.read_text(encoding="utf-8") + FRAG, encoding="utf-8")
    _quiet(_apply, root)
    return root


def _header(root: Path) -> str:
    return (root / INC_ROOT / "obj" / "obj_core.h").read_text(encoding="utf-8")


def _create_block(text: str) -> str:
    """The Doxygen block above `obj_create`."""
    at = text.index("obj_state_t *obj_create(")
    start = text.rindex("/**", 0, at)
    return text[start : text.index("*/", start) + 2]


class TestTheParamSetMatchesTheSignature:
    def test_a_parameter_that_is_gone_is_dropped(self, tmp_path):
        """`gain` is the scaffold's state field. Once `init_params` drive the
        constructor it is not a parameter at all, and the header said it was.
        """
        assert "@param gain" not in _create_block(
            _header(_project(tmp_path, "a"))
        )

    def test_every_real_parameter_is_documented(self, tmp_path):
        """Including the two jm synthesises for a 2-D array's extents — a
        reader of the header has no other way to learn they exist."""
        block = _create_block(_header(_project(tmp_path, "b")))
        for name in ("ref", "ref_dim0", "ref_dim1", "dwell"):
            assert f"@param {name}" in block

    def test_they_are_in_signature_order(self, tmp_path):
        block = _create_block(_header(_project(tmp_path, "c")))
        got = [
            ln.split("@param ")[1].split()[0]
            for ln in block.splitlines()
            if "@param " in ln
        ]
        assert got == ["ref", "ref_dim0", "ref_dim1", "dwell"]


class TestProseIsNeverRewritten:
    def test_the_brief_and_return_survive(self, tmp_path):
        """`@brief` is read back as the Python class docstring, so losing it
        would silently change the generated API's documentation. jm's own
        `@note Caller must call <stem>_destroy()` is no longer scaffolded on
        create() (gh-3080): a create() note reaches the class docstring now,
        and that one is false of a Python object."""
        block = _create_block(_header(_project(tmp_path, "d")))
        assert "@brief Create a obj instance." in block
        assert "Caller must call" not in block
        assert "@return Heap-allocated state" in block

    def test_an_authored_description_is_kept_byte_for_byte(self, tmp_path):
        """The manifest gains a parameter as well, so the declaration really
        is refreshed and the reconciler really does run.

        Authoring prose and re-applying an UNCHANGED manifest proves nothing:
        the declaration matches, so it is never replaced and the block is
        never reached. Measured — that version stayed green with the
        reconciler rewriting every description.
        """
        root = _project(tmp_path, "e")
        h = root / INC_ROOT / "obj" / "obj_core.h"
        h.write_text(
            h.read_text(encoding="utf-8").replace(
                " * @param dwell",
                " * @param dwell  Dwell time in samples. AUTHORED.",
            ),
            encoding="utf-8",
        )
        man = root / "objects" / "obj.toml"
        if not man.exists():
            man = root / "just-makeit.toml"
        man.write_text(
            man.read_text(encoding="utf-8")
            + '\n[[obj.init_params]]\nname = "extra"\ntype = "int"\n'
            'default = "1"\n',
            encoding="utf-8",
        )
        _quiet(_apply, root)
        text = _header(root)
        # the refresh happened...
        assert "@param extra" in text
        # ...and it did not cost the authored line
        assert " * @param dwell  Dwell time in samples. AUTHORED." in text

    def test_a_second_apply_changes_nothing(self, tmp_path):
        """Idempotence is what keeps `jm status --check` quiet. A reconciler
        that reordered or re-stamped on every run would make a project report
        drift against itself forever."""
        root = _project(tmp_path, "f")
        before = _header(root)
        _quiet(_apply, root)
        assert _header(root) == before


class TestTheReconcilerItself:
    """Unit-level, because the interesting cases are hard to scaffold."""

    BLOCK = (
        "/**\n"
        " * @brief Create.\n"
        " *\n"
        " * @param gain  Initial gain (default: 0.0f).\n"
        " * @param dwell  AUTHORED.\n"
        " * @return state.\n"
        " */"
    )

    def test_it_adds_drops_and_keeps_in_one_pass(self):
        out = reconcile_param_docs(
            self.BLOCK, "s_t *s_create(const float *ref, size_t dwell);"
        )
        assert "@param gain" not in out
        assert " * @param ref\n" in out
        assert " * @param dwell  AUTHORED." in out

    def test_a_block_with_no_params_gains_them_before_return(self):
        out = reconcile_param_docs(
            "/**\n * @brief M.\n * @return s.\n */", "s_t *s_create(int n);"
        )
        assert out.index("@param n") < out.index("@return")

    def test_an_unreadable_decl_leaves_the_block_alone(self):
        """Best-effort in the same direction as every other header reader: a
        shape jm cannot parse is not a licence to rewrite the author's file.
        """
        assert reconcile_param_docs(self.BLOCK, "not a declaration") == (
            self.BLOCK
        )

    def test_it_is_idempotent(self):
        decl = "s_t *s_create(const float *ref, size_t dwell);"
        once = reconcile_param_docs(self.BLOCK, decl)
        assert reconcile_param_docs(once, decl) == once


class TestReconcileDeclDocPicksTheAdjacentBlock:
    """gh-1257. `_reconcile_decl_doc` finds the Doxygen block above the
    declaration being replaced by searching `before` (all text preceding
    it) for `/\\*\\*.*?\\*/` anchored at the end. When an *earlier*,
    unrelated function's comment also starts with `/**`, a lazy `.*?` is
    not leftmost-shortest across the whole match: at the earlier start
    position it kept stretching past that block's own `*/`, right through
    the unchanged function's prototype and into the target's own comment,
    until *some* trailing `*/` satisfied the `\\Z` anchor. The reconciler
    then rewrote the SPAN's first `@param` group — which belonged to the
    unrelated, unchanged function — with the target's parameter names.
    """

    TWO_FN_HEADER = (
        "#ifndef X_H\n#define X_H\n\n"
        "/**\n"
        " * @brief Create.\n"
        " *\n"
        " * @param path some path\n"
        " * @param sample_type a hint\n"
        " * @param endian byte order\n"
        " * @return a thing\n"
        " */\n"
        "x_state_t *x_create(const char *path, int sample_type,"
        " int endian);\n\n"
        "/**\n"
        " * @brief Read samples.\n"
        " *\n"
        " * @param state the reader\n"
        " * @param n how many\n"
        " * @param out dest buffer\n"
        " * @param max_out capacity\n"
        " * @return count\n"
        " */\n"
        "size_t x_read(x_state_t *state, size_t n, float _Complex *out,"
        " size_t max_out);\n\n"
        "#endif\n"
    )

    def test_an_unrelated_earlier_functions_doc_is_untouched(self):
        new_decl = (
            "size_t x_read(x_state_t *state, size_t n, double *out,"
            " size_t max_out);"
        )
        text = self.TWO_FN_HEADER.replace(
            "size_t x_read(x_state_t *state, size_t n, float _Complex *out,"
            " size_t max_out);",
            new_decl,
        )
        out = _reconcile_decl_doc(text, new_decl)
        at = out.index("x_state_t *x_create(")
        start = out.rindex("/**", 0, at)
        create_block = out[start : out.index("*/", start) + 2]
        for name in ("path", "sample_type", "endian"):
            assert f"@param {name}" in create_block
        assert "@param state" not in create_block
        assert "@param n" not in create_block

    def test_the_replaced_functions_own_params_are_reconciled(self):
        new_decl = (
            "size_t x_read(x_state_t *state, size_t n, double *out,"
            " size_t max_out);"
        )
        text = self.TWO_FN_HEADER.replace(
            "size_t x_read(x_state_t *state, size_t n, float _Complex *out,"
            " size_t max_out);",
            new_decl,
        )
        out = _reconcile_decl_doc(text, new_decl)
        at = out.index(new_decl)
        start = out.rindex("/**", 0, at)
        read_block = out[start : out.index("*/", start) + 2]
        for name in ("state", "n", "out", "max_out"):
            assert f"@param {name}" in read_block
