"""An array written as a result field is pointed at ``multi_output``.

``result_fields = [{name = "indices", type = "uint64_t[]"}]`` is refused,
because a field is a scalar member of a C struct. The refusal said only
"unknown type", so doppler asked for a feature that already existed: a method
returns several arrays with ``variable_output`` and ``multi_output``.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from just_makeit import _config as C
from just_makeit import _record


def _manifest_error(ftype: str) -> str:
    cfg = {
        "nms": {
            "methods": [
                {
                    "name": "update",
                    "return_type": "nms_peaks_t",
                    "single": True,
                    "result_fields": [{"name": "indices", "type": ftype}],
                }
            ]
        }
    }
    (err,) = [e for e in C.manifest_type_errors(cfg) if "result field" in e]
    return err


def _flag_error(ftype: str) -> str:
    with pytest.raises(ValueError) as exc:
        _record.parse_result_field(f"indices:{ftype}")
    return str(exc.value)


@pytest.mark.parametrize("ftype", ["uint64_t[]", "float[]", "float[][]"])
def test_manifest_array_field_names_multi_output(ftype):
    assert "multi_output" in _manifest_error(ftype)


@pytest.mark.parametrize("ftype", ["uint64_t[]", "float[]", "float[][]"])
def test_flag_array_field_names_multi_output(ftype):
    assert "--multi-output" in _flag_error(ftype)


def test_a_typo_is_not_sent_to_multi_output():
    """Only an array spelling means "several arrays"."""
    assert "multi_output" not in _manifest_error("wat_t")
    assert "multi_output" not in _flag_error("wat_t")
