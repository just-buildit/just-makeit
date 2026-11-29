"""gh-2949: jm's two text caches are keyed by the text, and only by it.

`_object._extract_c_function_bodies` and `_stubs._line_starts` were the
suite's two hottest functions: `apply`'s fragment reconcile asks the first
of one fragment for every member, and `_node_span` asked the second's work
of one stub for every member -- each a full pass over the text, so a
command was quadratic in the size of what it reconciled. Each now answers a
text once per command, from a `per_process` dict (gh-2244) that `run_cli`
empties between commands.

A cache is only safe if a different input can never be answered from it.
The input is the text (and, for the bodies, the static flag), so that is
the key: not the path the text came from, not the object's identity, not
anything cheaper derived from it.

GATE: two texts of the same length that differ in content each get their
      own answer, and so do the two values of the static flag; the answer
      equals an uncached scan; a caller mutating its answer cannot reach the
      next caller; and a repeated question is answered without a second
      scan (so the cache is not vacuous).
"""

from __future__ import annotations

import ast

from just_makeit import _object, _stubs


def _c(body: str) -> str:
    return (
        "static int\nfoo(void)\n{\n    return " + body + ";\n}\n"
        "int\nbar(int x)\n{\n    return x;\n}\n"
    )


def test_a_different_text_of_the_same_length_is_its_own_key():
    one, two = _c("1"), _c("2")
    assert len(one) == len(two) and one != two
    assert _object._extract_c_function_bodies(one)["foo"].count("return 1")
    assert _object._extract_c_function_bodies(two)["foo"].count("return 2")


def test_the_static_flag_is_part_of_the_key():
    text = _c("1")
    assert set(_object._extract_c_function_bodies(text)) == {"foo"}
    assert set(
        _object._extract_c_function_bodies(text, require_static=False)
    ) == {"foo", "bar"}


def test_the_answer_is_the_scans_and_the_callers_own():
    text = _c("1")
    want = dict(_object._scan_function_bodies(text, True))
    got = _object._extract_c_function_bodies(text)
    assert got == want
    got["foo"] = "mutated"
    assert _object._extract_c_function_bodies(text) == want


def test_a_repeated_text_is_scanned_once(monkeypatch):
    calls = []
    real = _object._scan_function_bodies

    def counting(source, require_static):
        calls.append(source)
        return real(source, require_static)

    monkeypatch.setattr(_object, "_scan_function_bodies", counting)
    text = _c("3")
    _object._FUNCTION_BODIES.clear()
    _object._extract_c_function_bodies(text)
    _object._extract_c_function_bodies(text)
    assert calls == [text]


def _stub(name: str) -> str:
    return f"class A:\n    def {name}(self) -> int: ...\n"


def test_a_stub_of_the_same_length_is_its_own_key():
    one, two = _stub("ab"), "\n" + _stub("a")
    assert len(one) == len(two) and one != two
    for text, member in ((one, "ab"), (two, "a")):
        node = ast.parse(text).body[0].body[0]
        start, end = _stubs._node_span(text, node)
        assert text[start:end].startswith(f"def {member}("), (text, member)


def test_a_repeated_stub_is_split_once():
    text = _stub("c")
    _stubs._LINE_STARTS.clear()
    first = _stubs._line_starts(text)
    assert _stubs._line_starts(text) is first
    assert list(_stubs._LINE_STARTS) == [text]
