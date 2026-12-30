"""gh-1236: a composer's TABLE sub-tables are checked, and survive a save.

`_check_kind_module` walked a kind module's sub-tables whose rows are arrays of
tables, and reported an "unwalked sub-table" for any it had no vocabulary for --
its own comment says "adding a sub-table must not be a way back into the
silence". Its guard is `isinstance(rows, list)`, so a sub-table that is a plain
TABLE was never a candidate: a composer's `source`, `segment`, `timeline`,
`oo`, `json`, `cli` and `composer` fell out of the walk entirely.

gh-1234 is what that cost. `object` on a `source.fields` row passed in silence
and came out of the renderer as `KeyError: 'type'`, when `object` is a real key
one table over and this registry already knows how to say which. A misplaced
key is the *most likely* mistake on these tables precisely because they are
nested -- TOML binds whatever sits under the last header, so a key written two
lines too low lands here.

Measuring the vocabularies turned up the writer half too, unreported and worse
in effect than gh-1229's: a `source.fields` / `segment.fields` row was READ for
`complex`, `c_ptr`, `c_len` and `doc` and WRITTEN for none of them. `complex`
turns a complex64 stream back into a scalar; `c_ptr` / `c_len` (gh-1184) are
what let an owned array live in a nested struct member, so losing them makes
the generated C write to `<name>` / `n_<name>` against the author's own struct.
gh-1229 dropped a property; this changed emitted C.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).parent))

from just_makeit import _config as C  # noqa: E402
from just_makeit._keys import (  # noqa: E402
    KIND_DICT_TABLE_VOCAB,
    KIND_KEYS,
    KIND_NESTED_VOCAB,
    warn_unknown_keys,
)
from test_composer_codegen import _cfg  # noqa: E402

MOD = "wfm_compose"

#: A representative value for every key in every composer sub-table
#: vocabulary. Same contract as gh-1229's probe: a key with no representative
#: fails `test_every_accepted_key_has_a_representative`, so the gate cannot
#: fall behind `_keys`, and the fixture is checked before it is trusted
#: because a wrong shape reads as key loss.
_REPRESENTATIVE: dict[str, object] = {
    # composer field / computed rows
    "name": "iq",
    "type": "uint8_t*",
    "enum": "wfm_type",
    "default": "0",
    "bytes": True,
    "complex": True,
    "c_ptr": "sync.bits",
    "c_len": "sync.len",
    "coerce": "hex",
    "coerce_str_fn": "wfm_bits_parse",
    # gh-2710: the resolver a field's Python read goes through.
    "get_fn": "wfm_window",
    # gh-2753: the writer a field's Python setter goes through.
    "set_fn": "wfm_set_window",
    "aliases": ["i"],
    "doc": 'The "IQ" run.',
    "fn": "wfm_iq",
    # gh-1711: a source field's owned pointer
    "capsule": "p.frame.desc",
    "copy_fn": "frame_copy",
    "free_fn": "frame_free",
    "parse_fn": "frame_parse",
    "format_fn": "frame_format",
    # gh-1735: `parse_fn` takes a trailing `const char **why`.
    "parse_why": True,
    # source
    "object": "wfm_synth",
    "struct": "wfm_source_t",
    "type_name": "Synth",
    # gh-1914: `type` is what `discriminant` names, `freq` what `ranged`
    # does, and `tone` a value `factories` may take.
    "fields": [
        {"name": "type", "type": "int", "enum": "wfm_type"},
        {"name": "freq", "type": "double"},
    ],
    "computed": [{"name": "dur", "type": "double", "fn": "wfm_dur"}],
    "generates": {"generator": "nco", "bridge_fn": "wfm_bridge"},
    # gh-1381: source AND segment -- which fields take a (lo, hi) pair
    "ranged": [{"name": "freq", "flag": "WFM_RANGE_FREQ"}],
    # gh-2747: the resolver the source type's `fs` read goes through
    "fs_get_fn": "wfm_fs",
    # gh-2856: the whole-struct validator every write face calls
    "check_fn": "wfm_source_why",
    # gh-3119: a source's own fs against its segment's
    "fs_check_fn": "wfm_source_fs_why",
    # source.generates
    "generator": "nco",
    "bridge_fn": "wfm_bridge",
    "bridge_error_fn": "wfm_bridge_why",
    "state_type": "nco_state_t",
    "steps_fn": "nco_steps",
    "step_fn": "nco_step",
    "reset_fn": "nco_reset",
    "destroy_fn": "nco_destroy",
    "header": "nco/nco_core.h",
    "output_type": "float _Complex",
    # gh-2259: generator methods the source delegates.
    "methods": [],
    # segment
    "sources": "wfm_source_t",
    "sources_member": "srcs",
    "count_member": "n_srcs",
    "flat_sources": True,
    # timeline / oo
    "loop": ["a", "b"],
    "factories": ["tone"],
    "discriminant": "type",
    "composer_type_name": "Composer",
    # composer ergonomics
    "stream": True,
    "stream_block_default": "WC_BLOCK",
    "stream_doc": "Chunks.",
    "to_dict": True,
    "realtime": {"clk_new": "wfm_clk_new"},
    # json / cli
    "enabled": True,
    "to_json_fn": "wfm_to_json",
    "from_json_fn": "wfm_from_json",
    "from_file_fn": "wfm_from_file",
    "to_json_trailing": ["seed"],
    "include_dir": "${CMAKE_SOURCE_DIR}/vendor/cjson",
    # gh-1706: the delegated readers take a trailing `const char **why`.
    "from_json_why": True,
    "from_file_why": True,
}

#: `(table, vocabulary)` for every composer sub-table that is a TABLE.
_DICT_TABLES = sorted(
    (tbl, vocab)
    for (kind, tbl), vocab in KIND_DICT_TABLE_VOCAB.items()
    if kind == "composer"
)
#: `(outer, inner, vocabulary)` for the rows one level down.
_NESTED = sorted(
    (outer, inner, vocab)
    for (kind, outer, inner), vocab in KIND_NESTED_VOCAB.items()
    if kind == "composer"
)


#: The types a composer publishes are four, and each has its own name:
#: the one `type_name` representative would name the segment and timeline
#: for the source too, two types in one C file (gh-2838 refuses that).
_OWN_TYPE_NAME = {"segment": "Segment", "timeline": "Timeline"}


def _full(vocab: str, table: str = "") -> dict:
    """Every key *vocab* accepts, carrying its representative value."""
    row = {k: _REPRESENTATIVE[k] for k in sorted(KIND_KEYS[vocab])}
    if "type_name" in row and table in _OWN_TYPE_NAME:
        row["type_name"] = _OWN_TYPE_NAME[table]
    return row


def _warnings(cfg: dict) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        warn_unknown_keys(cfg)
    return buf.getvalue()


def _round_trip(tmp_path: pathlib.Path, cfg: dict) -> dict:
    C.save(tmp_path, cfg)
    return C.load(tmp_path)["module"][MOD]


# ── the vocabularies are complete and non-vacuous ────────────────────────────


def test_every_accepted_key_has_a_representative() -> None:
    """A key added to any composer sub-table vocabulary is covered here.

    The only hand-written list in the file, and it cannot fall behind `_keys`
    without saying so.
    """
    missing: dict[str, list[str]] = {}
    for _tbl, vocab in _DICT_TABLES:
        gap = sorted(k for k in KIND_KEYS[vocab] if k not in _REPRESENTATIVE)
        if gap:
            missing[vocab] = gap
    for _o, _i, vocab in _NESTED:
        gap = sorted(k for k in KIND_KEYS[vocab] if k not in _REPRESENTATIVE)
        if gap:
            missing[vocab] = gap
    assert not missing, f"no representative value for: {missing}"


def test_the_walk_covers_every_dict_subtable_the_dumper_writes() -> None:
    """Registration-free in the direction that matters: an ACCEPTED sub-table
    with no vocabulary is REPORTED, not skipped, so adding one cannot be a way
    back into the silence this issue is about.

    The condition is built rather than borrowed -- a made-up table name is
    already reported as an unknown module key, and gh-1232 stopped this branch
    from adding a second, contradictory message about the same mistake.
    """
    import just_makeit._keys as _k

    saved = _k.KIND_DICT_TABLE_VOCAB.pop(("composer", "timeline"))
    try:
        assert "has no key vocabulary" in _warnings(_cfg())
    finally:
        _k.KIND_DICT_TABLE_VOCAB[("composer", "timeline")] = saved


def test_a_clean_manifest_stays_silent(tmp_path: pathlib.Path) -> None:
    """The gate must not cry wolf on the shapes jm itself writes -- a
    validator that warns on valid input gets ignored, and then it is a gate
    that blocks nothing."""
    assert _warnings(_cfg()) == ""


# ── the reporting half (gh-1234's case) ──────────────────────────────────────


class TestAMisplacedKeyIsNamed:
    def test_object_on_a_segment_field_is_reported_at_load(self) -> None:
        """gh-1234's key, on the table it is still not valid for. gh-1711
        made `object` a SOURCE field key -- an owned pointer -- and a segment
        field has no such face, so the two tables have their own vocabularies
        and this one still names the key and where it IS valid."""
        cfg = _cfg()
        cfg["module"][MOD]["segment"]["fields"].append(
            {"name": "frame", "object": "frame.FrameDesc"}
        )
        w = _warnings(cfg)
        assert "unknown composer field key `object`" in w
        assert "init_param" in w  # where it IS valid

    def test_object_on_a_source_field_is_recognised(self) -> None:
        """gh-1711: on a source field it is the owned pointer's key. Alone it
        is refused at render instead, naming the functions it needs
        (`test_gh1234_refuse_what_jm_cannot_type`)."""
        cfg = _cfg()
        cfg["module"][MOD]["source"]["fields"].append(
            {"name": "frame", "object": "frame.FrameDesc"}
        )
        assert "`object`" not in _warnings(cfg)

    @pytest.mark.parametrize("tbl,_v", _DICT_TABLES)
    def test_a_typo_in_each_dict_subtable_is_reported(
        self, tbl: str, _v: str
    ) -> None:
        """Per table, not once: `source` being walked proves nothing about
        `oo`, which is the `_a_sweep_is_only_as_good_as_its_tree` shape."""
        cfg = _cfg()
        cfg["module"][MOD].setdefault(tbl, {})["deliberate_typo"] = "x"
        assert "deliberate_typo" in _warnings(cfg)

    @pytest.mark.parametrize("outer,inner,_v", _NESTED)
    def test_a_typo_one_level_down_is_reported(
        self, outer: str, inner: str, _v: str
    ) -> None:
        cfg = _cfg()
        tbl = cfg["module"][MOD].setdefault(outer, {})
        row = {"name": "x", "type": "double", "deliberate_typo": "y"}
        tbl[inner] = row if inner == "generates" else [row]
        assert "deliberate_typo" in _warnings(cfg)


# ── the writer half: what is accepted is preserved ───────────────────────────


class TestEveryAcceptedKeySurvivesASave:
    @pytest.mark.parametrize("tbl,vocab", _DICT_TABLES)
    def test_a_dict_subtable_round_trips(
        self, tbl: str, vocab: str, tmp_path: pathlib.Path
    ) -> None:
        cfg = _cfg()
        cfg["module"][MOD][tbl] = _full(vocab, tbl)
        back = _round_trip(tmp_path, cfg)[tbl]
        lost = sorted(k for k in _full(vocab, tbl) if k not in back)
        assert not lost, f"[module.X.{tbl}] keys dropped by C.save: {lost}"

    @pytest.mark.parametrize("outer,inner,vocab", _NESTED)
    def test_a_nested_row_round_trips(
        self, outer: str, inner: str, vocab: str, tmp_path: pathlib.Path
    ) -> None:
        """The half that was actually broken. A field row was read for
        `complex`, `c_ptr`, `c_len` and `doc` and written for none of them."""
        row = _full(vocab)
        rows = [row]
        if "set_fn" in row:
            # gh-2753: `set_fn` beside `bytes` / `complex` is refused at
            # load, so it rides on a scalar row of its own.
            rows = [
                {k: v for k, v in row.items() if k != "set_fn"},
                {"name": "w", "type": "size_t", "set_fn": row["set_fn"]},
            ]
        cfg = _cfg()
        # gh-1914: the probe rows replace the field `oo.discriminant` names.
        cfg["module"][MOD].pop("oo", None)
        cfg["module"][MOD].setdefault(outer, {})[inner] = (
            row if inner == "generates" else rows
        )
        got = _round_trip(tmp_path, cfg)[outer][inner]
        got = got if isinstance(got, dict) else {k: 0 for r in got for k in r}
        lost = sorted(k for k in row if k not in got)
        assert not lost, f"{outer}.{inner} keys dropped by C.save: {lost}"

    def test_the_probe_declares_nothing_jm_rejects(
        self, tmp_path: pathlib.Path
    ) -> None:
        """The fixture is checked before it is trusted. A wrong shape reads as
        key loss, which is the error rate gh-1229 measured the hard way."""
        cfg = _cfg()
        for tbl, vocab in _DICT_TABLES:
            cfg["module"][MOD][tbl] = _full(vocab, tbl)
        # gh-3119: `fs_check_fn` is handed the segment's own `fs`.
        seg = cfg["module"][MOD]["segment"]
        seg["fields"] = [*seg["fields"], {"name": "fs", "type": "double"}]
        _round_trip(tmp_path, cfg)
        assert "unknown" not in _warnings(cfg)


def test_the_field_keys_gh1234_names_come_from_the_vocabulary() -> None:
    """gh-1234's refusal lists the keys jm does NOT read on a composer field.
    That list is this vocabulary -- two copies would disagree the first time a
    key was added, and the message would then name a key as unread that the
    validator accepts.

    Asserted against the SOURCE, not with `is`. The first cut of this compared
    the objects, and `frozenset(x)` returns `x` unchanged for a frozenset --
    so the sabotage that was supposed to prove it armed passed instead. An
    equality check is no better: a literal copy that happens to agree today is
    exactly the state this forbids. What has to be true is that `_composer`
    does not spell the set at all.
    """
    import re

    src = (pathlib.Path(C.__file__).parent / "_composer.py").read_text(
        encoding="utf-8"
    )
    assign = [
        ln for ln in src.splitlines() if re.match(r"_FIELD_KEYS\s*=", ln)
    ]
    assert len(assign) == 1, f"expected one _FIELD_KEYS assignment: {assign}"
    assert assign[0].strip() == (
        "_FIELD_KEYS = _keys.COMPOSER_SOURCE_FIELD_KEYS"
    ), (
        "`_composer._FIELD_KEYS` must BE the registry's set, not a copy of "
        f"it: {assign[0].strip()!r}"
    )


def test_a_complex_field_stays_complex_through_a_save(
    tmp_path: pathlib.Path,
) -> None:
    """The named instance, spelled out. gh-1229 dropped a property; this
    changed the shape the binding marshals -- a complex64 stream came back as
    a scalar, and gh-1184's nested-member overrides came back as `<name>` /
    `n_<name>` against the author's own struct."""
    cfg = _cfg()
    cfg["module"][MOD]["source"]["fields"].append(
        {
            "name": "iq",
            "type": "uint8_t*",
            "complex": True,
            "c_ptr": "sync.bits",
            "c_len": "sync.len",
        }
    )
    back = _round_trip(tmp_path, cfg)
    got = next(f for f in back["source"]["fields"] if f["name"] == "iq")
    assert got.get("complex") is True
    assert got.get("c_ptr") == "sync.bits"
    assert got.get("c_len") == "sync.len"


# ── gh-1381: every key the RENDERER reads is in the vocabulary ───────────────


class _Recording(dict):
    """A dict that notes every key looked up in it -- present or not."""

    def __init__(self, data: dict, seen: "set[str]") -> None:
        super().__init__(data)
        self._seen = seen

    def get(self, key, default=None):  # type: ignore[override]
        self._seen.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self._seen.add(key)
        return super().__getitem__(key)

    def __contains__(self, key) -> bool:
        self._seen.add(key)
        return super().__contains__(key)


_COMPOSER_TABLES = sorted(
    t for (k, t) in KIND_DICT_TABLE_VOCAB if k == "composer"
)


def _accessors() -> "dict[str, tuple[object, str]]":
    """The sub-tables jm reads through an accessor that hands out a COPY.

    A copy made by ``dict(...)`` records nothing on the raw table, so those
    reads are recorded on what the accessor returns. A table absent here is
    read raw, and the raw table is recorded for every table regardless."""
    from just_makeit import _composer

    return {
        "source": (C, "composer_source"),
        "segment": (C, "composer_segment"),
        "timeline": (C, "composer_timeline"),
        "oo": (C, "composer_oo"),
        "composer": (C, "composer_stream"),
        "cli": (_composer, "composer_cli"),
    }


def _renderers() -> "list":
    """Every public ``_composer`` function taking ``(cfg, module)`` and
    requiring nothing else -- found, not listed, so a renderer added later is
    read by this gate the day it lands. gh-1725: the three it used to call by
    name missed ``render_cmake``, which reads ``json.include_dir``."""
    import inspect

    from just_makeit import _composer

    out = []
    for name, fn in vars(_composer).items():
        if name.startswith("_") or not inspect.isfunction(fn):
            continue
        if fn.__module__ != _composer.__name__:
            continue
        params = list(inspect.signature(fn).parameters.values())
        if [q.name for q in params[:2]] != ["cfg", "module"]:
            continue
        if any(q.default is inspect.Parameter.empty for q in params[2:]):
            continue
        out.append(fn)
    return out


def _variants() -> "list[dict]":
    """The fixture, once per branch that decides which keys are read.

    Every dict sub-table is present in each, because an absent one is read as
    ``.get(tbl, {})`` and a default records nothing. The JSON table runs both
    ways: delegated (``to_json_fn``), and generated -- the branch that reads
    ``header`` and ``include_dir``."""
    import copy

    from test_composer_codegen import _ranged_cfg

    base = _ranged_cfg()
    mod = base["module"][MOD]
    mod.setdefault("cli", {"enabled": True, "name": "wfmgen"})
    mod.setdefault("composer", {"stream": True, "to_dict": True})
    gen = copy.deepcopy(base)
    gen["module"][MOD]["json"] = {"enabled": True}
    return [base, gen]


def test_the_variants_carry_every_dict_subtable() -> None:
    """The recorder below can only see a table the fixture has."""
    for cfg in _variants():
        missing = set(_COMPOSER_TABLES) - set(cfg["module"][MOD])
        assert not missing, sorted(missing)


@pytest.mark.parametrize("tbl", _COMPOSER_TABLES)
def test_every_key_the_renderer_reads_is_accepted(
    tbl: str, monkeypatch
) -> None:
    """gh-1381. The vocabulary above was derived from the WRITER, and the one
    key the writer never had -- `ranged` -- was the one missing, so 0.77.0
    refused doppler's manifest for a key `_composer` reads to generate six
    fields. The issue asked for this direction, measured by RUNNING the
    renderer rather than grepping it: the table hands out a dict that records
    every key looked up, including the absent ones, which is exactly how a
    key the fixture lacks still gets caught.

    gh-1725: this covered `source` and `segment` only, through their
    accessors, under three renderers. `[module.X.json] header` is read off the
    raw table by `render_ext`, so a project naming its vendored cJSON got the
    right binding AND a load-time warning that the key had no effect. Every
    dict sub-table is now recorded -- raw and through its accessor -- under
    every `(cfg, module)` function `_composer` exports.
    """
    seen: "set[str]" = set()
    acc = _accessors().get(tbl)
    if acc is not None:
        owner, name = acc
        real = getattr(owner, name)
        monkeypatch.setattr(
            owner,
            name,
            lambda cfg, module, _r=real: _Recording(_r(cfg, module), seen),
        )
    renderers = _renderers()
    assert {"render_ext", "render_cmake", "render_cli"} <= {
        f.__name__ for f in renderers
    }
    for cfg in _variants():
        mod = cfg["module"][MOD]
        mod[tbl] = _Recording(mod[tbl], seen)
        for fn in renderers:
            fn(cfg, MOD)
    assert seen, f"no renderer read [module.X.{tbl}]"
    vocab = KIND_KEYS[KIND_DICT_TABLE_VOCAB[("composer", tbl)]]
    unknown = sorted(k for k in seen if isinstance(k, str) and k not in vocab)
    assert not unknown, (
        f"_composer reads [module.X.{tbl}] {unknown}, which the vocabulary "
        "does not accept -- a manifest carrying them is warned as having no "
        "effect"
    )
