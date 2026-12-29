"""gh-3168: a project declares the keys its own tools read off a method entry,
and jm stops warning that they have no effect -- there only.

doppler's saved-state gate reads ``caller_data = "<why>"`` off a method. jm
does not, so it warned on every apply. ``[project] method_keys`` is the twin
of gh-1752's ``composer_field_keys``. The bar these tests hold:

- a declared key is silent on every table that holds method entries;
- an undeclared key on the same row still warns -- a typo stays visible;
- a declared key on any OTHER table still warns, and so does a key declared
  in the other list;
- a listed name jm reads on any method is refused, as is a malformed list;
- the declaration and the key survive a save.
"""

from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "src"))

from just_makeit import _config as C  # noqa: E402
from just_makeit._keys import (  # noqa: E402
    project_own_key_errors,
    unknown_keys,
)
from just_makeit._report import Refusal  # noqa: E402

WHY = "the caller's test data, never saved"


def _cfg(own: "list[str] | None" = None) -> dict:
    """One method with the project's note on an object, on its view, and on a
    handle and a capsule module; ``own`` declared unless ``None``."""

    def rows() -> list:
        return [{"name": "score", "caller_data": WHY}]

    cfg: dict = {
        "project": {"name": "p"},
        "gain": {
            "methods": rows(),
            "views": [{"class_name": "GainView", "methods": rows()}],
        },
        "module": {
            kind: {"kind": kind, "methods": rows()}
            for kind in ("handle", "capsule")
        },
    }
    if own is not None:
        cfg["project"]["method_keys"] = own
    return cfg


def _reported(cfg: dict) -> "list[tuple[str, str]]":
    return [(u.kind, u.key) for u in unknown_keys(cfg)]


def test_every_method_table_warns_without_a_declaration() -> None:
    """Non-vacuous: undeclared, all four entries report the key."""
    assert sorted(_reported(_cfg())) == [
        ("capsule method", "caller_data"),
        ("handle method", "caller_data"),
        ("method", "caller_data"),
        ("method", "caller_data"),
    ]


def test_a_declared_key_is_silent_on_every_method_table() -> None:
    assert _reported(_cfg(["caller_data"])) == []


def test_a_misspelt_key_still_warns() -> None:
    cfg = _cfg(["caller_data"])
    cfg["gain"]["methods"][0]["caller_dta"] = WHY
    cfg["module"]["handle"]["methods"][0]["nogill"] = True
    assert _reported(cfg) == [
        ("method", "caller_dta"),
        ("handle method", "nogill"),
    ]


def test_a_declared_key_on_another_table_still_warns() -> None:
    cfg = _cfg(["caller_data"])
    cfg["gain"]["caller_data"] = WHY
    cfg["gain"]["methods"][0]["params"] = [{"name": "x", "caller_data": WHY}]
    assert _reported(cfg) == [
        ("object", "caller_data"),
        ("param", "caller_data"),
    ]


def test_the_composer_field_list_does_not_reach_a_method() -> None:
    cfg = _cfg()
    cfg["project"]["composer_field_keys"] = ["caller_data"]
    assert len(_reported(cfg)) == 4


@pytest.mark.parametrize("key", ["doc", "nogil"])
def test_a_key_jm_reads_is_refused(key: str) -> None:
    (err,) = project_own_key_errors(_cfg(["caller_data", key]))
    assert f"method_keys lists `{key}`, which jm reads on a method" in err


@pytest.mark.parametrize("value", ["caller_data", ["caller_data", 3], {}])
def test_a_malformed_list_is_refused(value: object) -> None:
    cfg = _cfg()
    cfg["project"]["method_keys"] = value
    (err,) = project_own_key_errors(cfg)
    assert "method_keys must be a list of key names" in err


def _object_only(own: "list[str]") -> dict:
    cfg = _cfg(own)
    del cfg["module"], cfg["gain"]["views"]
    return cfg


def test_load_refuses_it(tmp_path: pathlib.Path) -> None:
    C.save(tmp_path, _object_only(["doc"]))
    with pytest.raises(Refusal) as refused:
        C.load(tmp_path)
    assert "method_keys lists `doc`" in refused.value.report()


def test_the_declaration_and_the_key_survive_a_save(
    tmp_path: pathlib.Path,
) -> None:
    C.save(tmp_path, _object_only(["caller_data"]))
    cfg = C.load(tmp_path)
    assert cfg["project"]["method_keys"] == ["caller_data"]
    assert cfg["gain"]["methods"][0]["caller_data"] == WHY
