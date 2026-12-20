"""An array written as a result field is pointed at what declares it.

``result_fields = [{name = "indices", type = "uint64_t[]"}]`` is refused,
because a field is a scalar member of a C struct. The refusal said only
"unknown type", so doppler asked for a feature that already existed: a method
returns several arrays with ``variable_output`` and ``multi_output``. A
function has neither flag nor key for that, and fills out-params instead.
"""

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _jmrun import run_cli

from just_makeit import _config as C
from just_makeit import _keys
from just_makeit import _types as T

ARRAYS = ["uint64_t[]", "float[]", "float[][]"]
WAY = {"method": "multi_output", "function": "--out-param"}


def _row(ftype: str) -> dict:
    return {
        "name": "update",
        "return_type": "nms_peaks_t",
        "single": True,
        "result_fields": [{"name": "indices", "type": ftype}],
    }


def _manifest_error(face: str, ftype: str) -> str:
    kind = {
        "module": {"m": {"kind": face, "methods": [_row(ftype)]}},
    }
    cfg = {
        "method": {"nms": {"methods": [_row(ftype)]}},
        "function": {"module": {"util": {"functions": [_row(ftype)]}}},
    }.get(face, kind)
    (err,) = [e for e in C.manifest_type_errors(cfg) if "result field" in e]
    return err


def _flag_error(face: str, ftype: str, cwd: Path) -> str:
    target = {
        "method": ["method", "nms", "update"],
        "function": ["function", "update", "--module", "util"],
    }[face]
    r = run_cli(*target, "--result-field", f"indices:{ftype}", cwd=cwd)
    assert r.returncode != 0
    assert "is not a scalar" in r.stderr
    return r.stderr


@pytest.mark.parametrize("ftype", ARRAYS)
@pytest.mark.parametrize("face", WAY)
def test_manifest_array_field_names_its_own_way(face, ftype):
    err = _manifest_error(face, ftype)
    assert WAY[face] in err
    (other,) = set(WAY) - {face}
    assert WAY[other] not in err


@pytest.mark.parametrize("ftype", ARRAYS)
@pytest.mark.parametrize("face", WAY)
def test_flag_array_field_names_its_own_way(face, ftype, tmp_path):
    err = _flag_error(face, ftype, tmp_path)
    assert WAY[face] in err
    (other,) = set(WAY) - {face}
    assert WAY[other] not in err


@pytest.mark.parametrize("kind", ["capsule", "handle", "composer"])
def test_a_kind_with_neither_way_gets_no_hint(kind):
    err = _manifest_error(kind, "float[]")
    assert not [w for w in WAY.values() if w in err]


@pytest.mark.parametrize("face", WAY)
def test_a_typo_gets_no_hint(face, tmp_path):
    """Only an array spelling means "several arrays"."""
    for err in (
        _manifest_error(face, "wat_t"),
        _flag_error(face, "wat_t", tmp_path),
    ):
        assert not [w for w in WAY.values() if w in err]


def test_every_flag_and_key_named_is_one_the_command_has():
    """The advice cannot name what the command or manifest table refuses."""
    src = Path(C.__file__).parent
    keys = {
        "method": _keys.METHOD_KEYS,
        # `out` is a key of the param, not of the function.
        "function": _keys.FUNCTION_KEYS | _keys.FUNCTION_PARAM_KEYS,
    }
    for face in WAY:
        hint = T.result_field_array_hint("float[]", face)
        parser = (src / f"_cli_{face}.py").read_text(encoding="utf-8")
        flags = re.findall(r"--[a-z-]+", hint)
        assert flags
        for flag in flags:
            assert f'"{flag}"' in parser, (face, flag)
        # A key is spelled `key = true`, or is a snake_case word.
        named = re.findall(r"\b([a-z_]+) = true|\b([a-z]+_[a-z]+)\b", hint)
        assert named
        for key in (a or b for a, b in named):
            assert key in keys[face], (face, key)
