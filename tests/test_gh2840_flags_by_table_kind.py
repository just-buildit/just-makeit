"""A flag is a key of a table of a kind that lists it (gh-2840).

gh-2120's flag walk matched a key by NAME in every table, so a name that is
a flag on one table and something else on another was read as a flag on
both. An enum's ``enumerators = { single = 0, batch = 1 }`` named two of
jm's method flags and every command refused it ``must be true or false``;
the same walk would have respelled a prose ``"True"`` under a flag's name.

``_keys.typed_tables`` is the one typed walk: each table is walked by what
it IS, through the vocabularies the unknown-key walk checks it against.

- the enumerators of an enum, whatever they are called, are not flags;
- ``jm upgrade`` leaves such a value alone;
- every table `unknown_keys` checks, whose vocabulary lists a flag, is a
  table the flag walk reads, as the same kind (derived by spying on the
  one checker, not listed);
- ``jm upgrade`` says it respelled a flag only once the command kept it
  (the second half of the issue): a later refusal puts the manifest back,
  and the line above the refusal described a file that was as it was.
"""

import sys
from pathlib import Path

from _jmrun import run_cli

SRC = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(SRC))

from just_makeit import _keys  # noqa: E402

#: Names that are a method / row flag elsewhere, as an enum's enumerators.
_ENUMERATORS = "{ single = 0, batch = 1, strict = 2, why = 3, out = 4 }"


def _project(tmp_path: Path) -> Path:
    r = run_cli("new", "p", cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    return tmp_path / "p"


def _append(root: Path, text: str) -> Path:
    path = root / "just-makeit.toml"
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")
    return path


def test_enumerators_named_like_flags_are_not_flags(tmp_path):
    root = _project(tmp_path)
    _append(
        root,
        f'\n[[enum]]\nname = "mode"\nenumerators = {_ENUMERATORS}\n',
    )
    for verb in (["status", "--check"], ["apply"], ["upgrade"]):
        r = run_cli(*verb, cwd=root)
        assert "must be true or false" not in r.stderr, (verb, r.stderr)


def test_a_flag_name_on_a_table_that_lists_it_not_is_not_a_flag(tmp_path):
    """`bytes` is a composer field's flag; on an object it is an unknown
    key (advised, not refused), so its text is not read as a flag."""
    root = _project(tmp_path)
    r = run_cli("object", "e", cwd=root)
    assert r.returncode == 0, r.stderr
    path = next(
        p
        for p in [root / "just-makeit.toml", *root.glob("objects/*.toml")]
        if "\n[e]" in "\n" + p.read_text(encoding="utf-8")
    )
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "[e]\n", '[e]\nbytes = "some text"\n', 1
        ),
        encoding="utf-8",
    )
    r = run_cli("apply", cwd=root)
    assert "must be true or false" not in r.stderr, r.stderr
    assert r.returncode == 0, r.stderr


def test_upgrade_leaves_text_under_a_flags_name(tmp_path):
    root = _project(tmp_path)
    path = _append(
        root,
        '\n[[enum]]\nname = "mode"\n'
        'enumerators = { single = "True", batch = "False" }\n',
    )
    before = path.read_text(encoding="utf-8")
    r = run_cli("upgrade", cwd=root)
    assert "respelled" not in r.stdout, r.stdout
    assert path.read_text(encoding="utf-8") == before


def test_a_real_flag_is_still_refused_and_respelled(tmp_path):
    root = _project(tmp_path)
    r = run_cli("object", "e", cwd=root)
    assert r.returncode == 0, r.stderr
    path = next(
        p
        for p in [root / "just-makeit.toml", *root.glob("objects/*.toml")]
        if "\n[e]" in "\n" + p.read_text(encoding="utf-8")
    )
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "[e]\n", '[e]\nstreamable = "True"\n', 1
        ),
        encoding="utf-8",
    )
    r = run_cli("apply", cwd=root)
    assert r.returncode != 0
    assert 'e: streamable = "True"' in r.stderr, r.stderr
    r = run_cli("upgrade", cwd=root)
    assert r.returncode == 0, r.stderr
    assert "e.streamable" in r.stdout, r.stdout
    assert 'streamable = "True"' not in path.read_text(encoding="utf-8")


def test_upgrade_does_not_claim_a_respell_a_refusal_undid(tmp_path):
    """`streamable = "True"` is respelled, then `no_reset = "yes"` is
    refused at the load after it: the file is put back, so the output must
    not say it was respelled (one case of the buffer below)."""
    root = _project(tmp_path)
    r = run_cli("object", "e", cwd=root)
    assert r.returncode == 0, r.stderr
    path = next(
        p
        for p in [root / "just-makeit.toml", *root.glob("objects/*.toml")]
        if "\n[e]" in "\n" + p.read_text(encoding="utf-8")
    )
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "[e]\n", '[e]\nstreamable = "True"\nno_reset = "yes"\n', 1
        ),
        encoding="utf-8",
    )
    before = path.read_text(encoding="utf-8")
    r = run_cli("upgrade", cwd=root)
    assert r.returncode != 0, r.stdout
    assert "no_reset = 'yes' must be true or false" in r.stderr, r.stderr
    assert path.read_text(encoding="utf-8") == before
    assert "respelled" not in r.stdout, r.stdout
    assert "e.streamable" not in r.stdout, r.stdout


def test_a_refused_upgrade_prints_no_report_line(tmp_path, monkeypatch):
    """The whole upgrade's output is held until it succeeds: the schema
    steps (`migrating ...`, `create ...`) and the repairs all print before
    the LAST step, and a refusal there puts the project back. A stale
    project upgrades and says so; the same upgrade, refused at its final
    step, says none of it (the refusal is on stderr)."""
    import shutil

    from just_makeit import _report, _upgrade

    frozen = SRC / "just_makeit" / "examples" / "stale_project" / "tree"
    ok = tmp_path / "ok"
    shutil.copytree(frozen, ok)
    r = run_cli("upgrade", cwd=ok)
    assert r.returncode == 0, r.stderr
    assert "migrating schema" in r.stdout, r.stdout

    bad = tmp_path / "bad"
    shutil.copytree(frozen, bad)

    def refuse(root):
        raise _report.Refusal("a later step refuses")

    monkeypatch.setattr(_upgrade, "_report_repairs", refuse)
    r = run_cli("upgrade", cwd=bad)
    assert r.returncode != 0, r.stdout
    assert "a later step refuses" in r.stderr, r.stderr
    # Only the undo's own notice: every line the upgrade itself said
    # (`migrating`, `  create`, `  update`, `project is now`) is held back.
    assert r.stdout.startswith("just-makeit: put back"), r.stdout
    assert not [
        ln
        for ln in r.stdout.splitlines()
        if ln.startswith(("migrating", "  create", "  update", "project is"))
    ], r.stdout


#: One table of every shape `unknown_keys` walks, rows named so a path
#: reads. The kinds are not listed: the test asks the checker.
_FIXTURE = {
    "project": {"name": "p", "perf": "true"},
    "o": {
        "streamable": True,
        "state": [{"name": "s", "opaque": True}],
        "init_params": [{"name": "i", "optional": True}],
        "init_groups": [{"group": "g"}],
        "properties": [{"name": "pr", "writable": True}],
        "extra_methods": [{"name": "x", "fn": "f"}],
        "methods": [
            {
                "name": "m",
                "variable_output": True,
                "params": [{"name": "q", "out": True}],
            }
        ],
        "views": [
            {
                "class_name": "V",
                "init_params": [{"name": "vi"}],
                "properties": [{"name": "vp"}],
                "methods": [
                    {"name": "vm", "params": [{"name": "vq", "out": True}]}
                ],
            }
        ],
    },
    "module": {
        "plain": {
            "no_generate": True,
            "functions": [
                {
                    "name": "fn",
                    "inline": True,
                    "params": [{"name": "fp", "out": True}],
                }
            ],
        },
        "h": {
            "kind": "handle",
            "no_generate": True,
            "methods": [
                {"name": "hm", "nogil": True, "args": [{"name": "a"}]}
            ],
            "getters": [
                {"fn": "g", "cache": True, "fields": [{"name": "gf"}]}
            ],
            "factories": [{"name": "fa", "init_params": [{"name": "fi"}]}],
            "create_args": [{"name": "ca", "kwonly": True}],
            "create_post": [{"fn": "cp"}],
            "depends_on": [{"name": "d", "link": True}],
        },
        "c": {
            "kind": "capsule",
            "methods": [{"name": "cm", "caller_out": True}],
            "properties": [{"name": "cprop", "writable": True}],
            "init_params": [{"name": "ci"}],
            "depends_on": [{"name": "d"}],
        },
        "k": {
            "kind": "composer",
            "sample_type": True,
            "extra_methods": [{"name": "ke", "nogil": True}],
            "serializers": [{"name": "ks"}],
            "settings": [{"name": "kt"}],
            "depends_on": [{"name": "d"}],
            "methods": [{"name": "km", "caller_out": True}],
            "source": {
                "generates": {"bridge_fn": "b"},
                "fields": [{"name": "sf", "bytes": True}],
                "computed": [{"name": "sc"}],
            },
            "segment": {
                "flat_sources": True,
                "fields": [{"name": "gf", "complex": True}],
            },
            "timeline": {"type_name": "T"},
            "oo": {},
            "composer": {"stream": True},
            "json": {"enabled": True},
            "cli": {"enabled": True},
        },
    },
}


def _checked(monkeypatch, cfg):
    """``[(kind, table)]`` for every table the unknown-key walk checks."""
    seen = []
    real = _keys._check

    def spy(kind, where, table, own=frozenset()):
        seen.append((kind, table))
        return real(kind, where, table, own)

    monkeypatch.setattr(_keys, "_check", spy)
    _keys.unknown_keys(cfg)
    return seen


def test_every_checked_table_with_a_flag_is_read_as_that_kind(monkeypatch):
    walked = {id(t): s for _p, t, s in _keys.typed_tables(_FIXTURE)}
    seen = _checked(monkeypatch, _FIXTURE)
    flagged = [
        (kind, table)
        for kind, table in seen
        if _keys.KIND_KEYS[kind] & _keys.FLAG_KEYS
    ]
    # The fixture reaches every kind that can hold a flag: a kind added to
    # KIND_KEYS with a flag fails here until the fixture has one.
    kinds = {kind for kind, _t in flagged}
    want = {k for k, v in _keys.KIND_KEYS.items() if v & _keys.FLAG_KEYS}
    # A hint kind: a composer has no `methods` key, so no walk reaches it.
    want -= {"composer method"}
    assert want <= kinds, sorted(want - kinds)
    wrong = [
        (kind, walked.get(id(table)))
        for kind, table in flagged
        if walked.get(id(table)) != kind
    ]
    assert not wrong, f"checked as one kind, flag-walked as another: {wrong}"
