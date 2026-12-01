"""The teardown record and ``[[<obj>.teardown_accepted]]``: read, never used.

gh-3014. A module object's ``destroy``, ``__exit__`` and ``tp_dealloc`` are
replaced only when jm can PROVE the whole body is its own, and the proof is a
digest of the exact body it last wrote (`_teardown_record`), kept in the
manifest (``[module.X] applied_teardown``, `_config.record_teardown`). A
finding about a kept body the author accepts is a row of
``[[<obj>.teardown_accepted]]`` (or the same table on a view), which changes
only what `status` reports.

This change builds both and switches neither on: no command writes the record
or reads a row. Every expectation here is written by hand.

- **The digest** is of the exact spelling: layout between tokens is the one
  thing ignored, and ``"ab"`` is not ``"a" "b"``, a comment is its text,
  ``a++b`` is not ``a+ +b``, and a body that cannot be read exactly has no
  digest.
- **The record** claims exactly the text whose digest it holds, in the class
  and function it names; an edited, merged or copied one claims nothing more.
- **The manifest** refuses a malformed value when it loads, naming it.
- **Nothing uses them yet:** `apply` and the member verbs leave the manifest
  without a record.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from _jmrun import run_cli

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from just_makeit import _config as C  # noqa: E402
from just_makeit import _ctext  # noqa: E402
from just_makeit import _teardown_record as R  # noqa: E402

BODY = "static PyObject *\nS_destroy(SObject *self)\n{\n    return NULL;\n}"
ZERO = "sha256:" + "0" * 64


# -- the digest ---------------------------------------------------------------


def test_the_digest_is_a_sha256_of_the_exact_spelling():
    d = R.digest(BODY)
    assert d.startswith("sha256:") and len(d) == len("sha256:") + 64
    assert d == d.lower()


@pytest.mark.parametrize(
    "a, b",
    [
        # layout between tokens
        ("f(a,b);", "f( a ,\n\tb ) ;"),
        ("int x;", "int   x ;"),
        # a trailing newline is a gap, not a token
        ("f(); /* x */", "f(); /* x */\n"),
        # a directive's own text is kept, so its spelling is the same
        ("#if A\nf();\n#endif", "#if A\n  f( );\n#endif"),
    ],
)
def test_layout_alone_does_not_change_the_digest(a, b):
    assert R.digest(a) == R.digest(b)


@pytest.mark.parametrize(
    "a, b",
    [
        ('f("ab");', 'f("a" "b");'),  # as spelled, not as concatenated
        ("a++b", "a+ +b"),
        ("f(); /* x */", "f(); /*  x */"),  # a comment is its text
        ("f();", "f(); /* mine */"),
        ("f();", "f();;"),
        ('f("\\x1" "2");', 'f("\\x12");'),
        ("#if 0\nf();\n#endif", "#if 1\nf();\n#endif"),
        ("g(1'000);", "g(1000);"),
    ],
)
def test_any_other_difference_changes_the_digest(a, b):
    assert R.digest(a) != R.digest(b)


def test_dead_text_is_in_the_digest():
    """A comment or a statement inside `#if 0` is the author's to write."""
    live = "f();\n#if 0\n  g();\n#endif"
    assert R.digest(live) != R.digest("f();\n#if 0\n  h();\n#endif")
    assert R.digest(live) != R.digest("f();\n#if 0\n#endif")


@pytest.mark.parametrize(
    "text",
    ['s = "never ends;', "/* never ends", 'R"x(raw)x"', "a ??= b", "x = '\\"],
)
def test_a_body_that_cannot_be_read_exactly_has_no_digest(text):
    with pytest.raises(_ctext.Unreadable):
        R.digest(text)


# -- the record ---------------------------------------------------------------


def test_a_record_claims_exactly_the_text_it_holds():
    rec = R.remember({}, "src", "destroy", BODY)
    assert R.matches(rec, "src", "destroy", BODY)
    # the layout of the formatted text, not its tokens, may differ
    assert R.matches(rec, "src", "destroy", BODY.replace("    ", "  "))
    assert not R.matches(
        rec, "src", "destroy", BODY.replace("NULL", "NULL; /* mine */")
    )
    assert R.matches(rec, "src", "destroy", BODY + " ")  # a gap, not a token
    # another class, another function, or nothing recorded: never
    assert not R.matches(rec, "other", "destroy", BODY)
    assert not R.matches(rec, "src", "exit", BODY)
    assert not R.matches({}, "src", "destroy", BODY)


def test_a_record_copied_to_another_class_claims_only_that_text():
    """A merge or a copy carries the digest, which names the text, not who
    wrote it: another body under it is not proved."""
    rec = R.remember({}, "a", "destroy", BODY)
    moved = {("b", fn): d for (_a, fn), d in rec.items()}
    assert R.matches(moved, "b", "destroy", BODY)  # the same text, no more
    assert not R.matches(moved, "b", "destroy", BODY.replace("NULL", "0"))


def test_an_unreadable_body_is_never_proved():
    rec = R.remember({}, "src", "destroy", BODY)
    assert not R.matches(rec, "src", "destroy", 's = "never ends;')


def test_keep_or_clear_keeps_the_proof_while_the_body_matches_it():
    rec = R.remember({}, "src", "destroy", BODY)
    # the body is unchanged: the entry stays, whatever the render now says
    assert R.keep_or_clear(rec, "src", "destroy", BODY) == rec
    assert (
        R.keep_or_clear(rec, "src", "destroy", BODY.replace("    ", "\t"))
        == rec
    )
    # the author edited it: no longer matching, cleared -- and only then
    assert (
        R.keep_or_clear(rec, "src", "destroy", BODY.replace("NULL", "0")) == {}
    )
    # another function of the class is untouched by the one that changed
    both = R.remember(rec, "src", "exit", "g();")
    assert R.keep_or_clear(both, "src", "exit", "g(); /* x */") == rec
    # nothing recorded: nothing to keep
    assert R.keep_or_clear({}, "src", "destroy", BODY) == {}


def test_remember_replaces_the_digest_of_a_body_just_written():
    old = R.remember({}, "src", "destroy", BODY)
    new = R.remember(old, "src", "destroy", "static void\nS(void)\n{\n}")
    assert list(new) == [("src", "destroy")]
    assert new[("src", "destroy")] != old[("src", "destroy")]


def test_forget_drops_a_class_or_one_function_and_moves_nothing():
    rec = R.remember(
        R.remember({}, "a", "destroy", "f();"), "a", "exit", "g();"
    )
    rec = R.remember(rec, "b", "destroy", "h();")
    assert sorted(R.forget(rec, "a", "exit")) == [
        ("a", "destroy"),
        ("b", "destroy"),
    ]
    assert sorted(R.forget(rec, "a")) == [("b", "destroy")]
    assert R.forget(rec, "zzz") == rec


def test_the_record_round_trips_through_its_entries():
    rec = R.remember(
        R.remember({}, "b", "exit", "g();"), "a", "dealloc", "f();"
    )
    entries = R.dump(rec)
    assert entries == sorted(entries) and entries[0].startswith(
        "a.dealloc=sha256:"
    )
    assert R.parse(entries) == rec


@pytest.mark.parametrize(
    "value, count",
    [
        ("src.destroy=" + ZERO, 1),  # a string, not a list
        (["junk"], 1),
        ([f"src.close={ZERO}"], 1),  # not a teardown function
        ([f"SRC.destroy={ZERO}"], 1),  # not a fragment id
        (["src.destroy=sha256:" + "0" * 63], 1),
        (["src.destroy=sha256:" + "G" * 64], 1),
        ([f"src.destroy={ZERO}", f"src.destroy={ZERO}"], 1),  # twice
        ([f"a.exit={ZERO}", 5, "junk"], 2),
    ],
)
def test_a_malformed_record_is_refused_with_every_problem(value, count):
    with pytest.raises(R.MalformedRecord) as e:
        R.parse(value)
    assert len(e.value.problems) == count, e.value.problems


# -- the manifest ----------------------------------------------------------------


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "p"
    for argv in (
        ("new", "p", str(root), "--module", "gen", "--no-c-prefix"),
        ("object", "src", "--module", "gen", "--state", "gain:double:1.0"),
    ):
        r = run_cli(*argv, cwd=tmp_path if argv[0] == "new" else root)
        assert r.returncode == 0, r.stdout + r.stderr
    return root


def _row(**kw) -> str:
    row = {"function": "exit", "finding": "wrong exception", "body": ZERO,
           "reason": "deliberate"}  # fmt: skip
    row.update(kw)
    text = "\n[[src.teardown_accepted]]\n"
    for k, v in row.items():
        text += f"{k} = {v!r}\n".replace("'", '"')
    return text


def _status(root: Path):
    return run_cli("status", cwd=root)


def test_a_well_formed_row_loads_and_is_read(tmp_path):
    root = _project(tmp_path)
    toml = root / "objects" / "src.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8") + _row(), encoding="utf-8"
    )
    r = _status(root)
    assert r.returncode == 0, r.stdout + r.stderr
    cfg = C.load(root)
    (row,) = C.teardown_accepted(cfg, "src")
    assert (row["function"], row["finding"], row["reason"]) == (
        "exit", "wrong exception", "deliberate",
    )  # fmt: skip
    assert C.teardown_accepts(
        cfg, "src", None, "exit", "wrong exception", ZERO
    )
    # the finding names the expected value, and the digest the exact body:
    # a different finding or a different body is not accepted
    assert not C.teardown_accepts(cfg, "src", None, "exit", "other", ZERO)
    assert not C.teardown_accepts(
        cfg, "src", None, "exit", "wrong exception", "sha256:" + "1" * 64
    )
    assert not C.teardown_accepts(
        cfg, "src", None, "destroy", "wrong exception", ZERO
    )


@pytest.mark.parametrize(
    "row, says",
    [
        (_row(function="close"), "`function` must be one of"),
        (_row(finding=""), "`finding` must be non-empty text"),
        (_row(reason="  "), "`reason` must be non-empty text"),
        (_row(body="sha256:abc"), "`body` must be a digest"),
        (_row(body="md5:" + "0" * 32), "`body` must be a digest"),
        (_row() + _row(), "duplicate of an earlier row"),
        (
            _row() + '\n[[src.teardown_accepted]]\nfunction = "exit"\n',
            "is required",
        ),
        (
            _row() + _row(note="x").replace("deliberate", "d2"),
            "unknown key `note`",
        ),
        ('\nteardown_accepted = "x"\n', "must be a list of tables"),
    ],
)
def test_a_malformed_row_is_refused_when_the_manifest_loads(
    tmp_path, row, says
):
    root = _project(tmp_path)
    toml = root / "objects" / "src.toml"
    text = toml.read_text(encoding="utf-8")
    # a bare key belongs to `[src]`, not to the last table of the file
    toml.write_text(
        text.replace("[src]\n", "[src]" + row, 1)
        if row.lstrip().startswith("teardown")
        else text + row,
        encoding="utf-8",
    )
    r = _status(root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert says in r.stdout + r.stderr, r.stdout + r.stderr


def test_the_same_table_on_a_view_is_read_and_checked(tmp_path):
    root = _project(tmp_path)
    run = run_cli("view", "src", "Burst", "--module", "gen",
                  "--create-fn", "src_create_burst", cwd=root)  # fmt: skip
    assert run.returncode == 0, run.stdout + run.stderr
    toml = root / "objects" / "src.toml"
    good = (
        "\n[[src.views.teardown_accepted]]\n"
        'function = "destroy"\nfinding = "f"\n'
        f'body = "{ZERO}"\nreason = "r"\n'
    )
    toml.write_text(toml.read_text(encoding="utf-8") + good, encoding="utf-8")
    assert _status(root).returncode == 0
    cfg = C.load(root)
    view = C.views(cfg, "src")[0]
    assert len(C.teardown_accepted(cfg, "src", view)) == 1
    assert C.teardown_accepted(cfg, "src") == []
    bad = good.replace('function = "destroy"', 'function = "stop"')
    toml.write_text(
        toml.read_text(encoding="utf-8").replace(good, bad), encoding="utf-8"
    )
    r = _status(root)
    assert r.returncode != 0 and "src.views(Burst).teardown_accepted[0]" in (
        r.stdout + r.stderr
    )


def test_a_malformed_record_is_refused_when_the_manifest_loads(tmp_path):
    root = _project(tmp_path)
    mod = root / "modules" / "gen.toml"
    mod.write_text(
        mod.read_text(encoding="utf-8") + 'applied_teardown = ["junk"]\n',
        encoding="utf-8",
    )
    r = _status(root)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "module.gen.applied_teardown" in r.stdout + r.stderr


# -- the writer --------------------------------------------------------------------


def test_record_teardown_edits_one_line_and_changes_nothing_else(tmp_path):
    root = _project(tmp_path)
    mod = root / "modules" / "gen.toml"
    before_main = (root / "just-makeit.toml").read_bytes()
    assert (
        mod.read_text(encoding="utf-8") == '[module.gen]\nobjects = ["src"]\n'
    )
    rec = R.remember(
        R.remember({}, "src", "exit", "g();"), "src", "destroy", "f();"
    )
    cfg = C.load(root)
    notes = C.record_teardown(root, cfg, "gen", rec)
    assert len(notes) == 1 and "applied_teardown" in notes[0]
    lines = mod.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "[module.gen]"
    assert lines[1].startswith("applied_teardown = [")
    assert lines[2] == 'objects = ["src"]' and len(lines) == 3
    assert (root / "just-makeit.toml").read_bytes() == before_main
    assert C.applied_teardown(C.load(root), "gen") == rec
    # a command that changes nothing must not touch the manifest
    written = mod.read_bytes()
    assert C.record_teardown(root, C.load(root), "gen", rec) == []
    assert mod.read_bytes() == written
    # an empty record removes the key and leaves the file as it was
    assert len(C.record_teardown(root, C.load(root), "gen", {})) == 1
    assert (
        mod.read_text(encoding="utf-8") == '[module.gen]\nobjects = ["src"]\n'
    )


def test_a_hand_written_record_proves_nothing_but_its_digest(tmp_path):
    """jm does not refuse a hand-written `applied_*` value: it only knows
    the key. So a record copied from another project claims exactly the
    text whose digest it holds, and nothing it names more broadly."""
    root = _project(tmp_path)
    mod = root / "modules" / "gen.toml"
    fake = f"src.destroy={R.digest('f();')}"
    mod.write_text(
        mod.read_text(encoding="utf-8") + f'applied_teardown = ["{fake}"]\n',
        encoding="utf-8",
    )
    rec = C.applied_teardown(C.load(root), "gen")
    assert R.matches(rec, "src", "destroy", "f( );")
    assert not R.matches(rec, "src", "destroy", "f(); /* edited */")
    assert not R.matches(rec, "src", "exit", "f();")


# -- off ---------------------------------------------------------------------------


def test_no_command_writes_the_record_yet(tmp_path):
    root = _project(tmp_path)
    for argv in (
        ("apply",),
        ("method", "src", "poke", "--module", "gen", "--arg-type", "void",
         "--return-type", "float"),
        ("property", "src", "level", "--module", "gen", "--type", "double"),
        ("apply",),
    ):  # fmt: skip
        r = run_cli(*argv, cwd=root)
        assert r.returncode == 0, (argv, r.stdout + r.stderr)
    for p in [root / "just-makeit.toml", *root.glob("*/*.toml")]:
        assert "applied_teardown" not in p.read_text(encoding="utf-8"), p


def test_jm_script_names_an_accepted_row_and_does_not_replay_it(tmp_path):
    root = _project(tmp_path)
    toml = root / "objects" / "src.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8") + _row(), encoding="utf-8"
    )
    r = run_cli("script", cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[[src.teardown_accepted]] (exit) is not replayed" in r.stdout
    assert ZERO not in r.stdout
