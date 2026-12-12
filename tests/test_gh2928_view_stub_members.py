"""A class's stub declares what its binding defines, view shapes included.

GATE: the members of every stubbed class are the rows its binding renders.

gh-2928: a view with its own ``init_params`` (gh-504) had ``get_<field>``
and ``set_<field>`` in its method table and no entry for them in the
``.pyi``. The stub renders a view from an overlay of its parent
(`_stubs.view_overlay`), which dropped the parent's ``state`` to steer
``__init__``, while the binding (`_object._make_view_ctx`) went on reading
it. So everything the stub derives from state was missing: the accessors,
a controllable field's per-call override on ``step()`` / ``steps()``, and
the class Examples' getter lines, which only the runtime docstring kept.

The cases are not listed. Every class every ``.pyi`` declares is paired
with the C that defines its type, and the two are compared:

- members, both directions, from the ``PyMethodDef`` and ``PyGetSetDef``
  rows and the type's iteration slots;
- the parameters of ``step`` and ``steps``, from the C that parses them;
- the doctest lines of the class docstring, against ``tp_doc``.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

from _jmrun import run_cli

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from just_makeit import _config as C  # noqa: E402
from just_makeit import _docsync as DS  # noqa: E402
from just_makeit._textio import write_text  # noqa: E402

#: The class names the fixture declares. A pairing that silently found
#: fewer would compare fewer, so the set is asserted.
VIEWS_OWN_CTOR = {"Own", "Far", "Over", "IpOwn"}
VIEWS_INHERITING = {"Inh", "FarInh", "IpInh"}
PARENTS = {"Rc", "Ip", "Solo"}


def _ok(*args: str, cwd: Path) -> None:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, (args, r.stdout, r.stderr)


def _edit(root: Path, obj: str, old: str, new: str) -> None:
    """Replace *old*, found exactly once, in the manifest of *obj*."""
    frag = root / "objects" / f"{obj}.toml"
    path = frag if frag.is_file() else root / "just-makeit.toml"
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (old, text)
    write_text(path, text.replace(old, new))


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    """Every view shape, over parents carrying every state-derived member."""
    base = tmp_path_factory.mktemp("gh2928")
    _ok("new", "pp", cwd=base)
    root = base / "pp"
    _ok("module", "m", cwd=root)
    _ok("module", "far", cwd=root)
    # A standalone object, whose two faces come from the other stub writer.
    _ok(
        "object", "solo", "--arg-type", "float", "--return-type", "float",
        "--state", "gain:double:1.0", "--state", "taps:float[4]", cwd=root,
    )  # fmt: skip
    _ok(
        "object", "rc", "--module", "m", "--arg-type", "void",
        "--return-type", "float", "--streamable", "--serializable",
        "--state", "gain:double:1.0", "--state", "n:int:4",
        "--state", "taps:float[4]", cwd=root,
    )  # fmt: skip
    _edit(
        root, "rc", 'name = "gain"\n', 'name = "gain"\ncontrollable = true\n'
    )
    # The fragment is create-only: render it again with the override.
    (root / "native" / "src" / "m" / "m_ext_rc.c").unlink()
    _ok("apply", cwd=root)
    # A parent whose constructor is `init_params` and which has state too.
    _ok(
        "object", "ip", "--module", "m", "--arg-type", "float",
        "--return-type", "float", "--state", "level:double:2.0",
        "--init-param", "size:int:8", cwd=root,
    )  # fmt: skip
    _ok("method", "rc", "tweak", "--module", "m", cwd=root)
    _ok("method", "rc", "hidden", "--module", "m", cwd=root)
    _ok("method", "rc", "anyargs", "--module", "m", "--varargs", cwd=root)
    _ok(
        "property", "rc", "rate", "--module", "m", "--type", "double",
        "--writable", cwd=root,
    )  # fmt: skip
    # A property reading a state field, which the stub must not call
    # writable for any class.
    _ok("property", "rc", "n", "--module", "m", "--type", "int", cwd=root)

    def view(obj: str, name: str, module: str, *extra: str) -> None:
        _ok(
            "view", obj, name, "--module", module,
            "--create-fn", f"pp_{obj}_create_{name.lower()}", *extra,
            cwd=root,
        )  # fmt: skip

    view("rc", "Own", "m", "--init-param", "k:int:2")
    view("rc", "Inh", "m")
    view("rc", "Far", "far", "--init-param", "k:int:2")
    view("rc", "FarInh", "far")
    view(
        "rc", "Over", "m", "--init-param", "k:int:2",
        "--exclude-method", "hidden", "--exclude-property", "n",
    )  # fmt: skip
    view("ip", "IpOwn", "m", "--init-param", "depth:int:3")
    view("ip", "IpInh", "m")
    # A view's own members: a method added, an inherited one re-documented,
    # and a property only it has.
    _ok("method", "rc", "added", "--module", "m", "--view", "Over", cwd=root)
    _ok(
        "method", "rc", "tweak", "--module", "m", "--view", "Over",
        "--doc", "Tweak, as Over means it.", cwd=root,
    )  # fmt: skip
    _ok(
        "property", "rc", "only", "--module", "m", "--view", "Over",
        "--type", "double", cwd=root,
    )  # fmt: skip
    # A documented view is the one whose `tp_doc` carries the whole block.
    for obj, names in (("rc", ("Own", "Inh", "Far", "FarInh", "Over")),
                       ("ip", ("IpOwn", "IpInh"))):  # fmt: skip
        for name in names:
            _edit(
                root,
                obj,
                f'class_name = "{name}"\n',
                f'class_name = "{name}"\ndoc = "The {name} class."\n',
            )
    _ok("apply", cwd=root)
    return root


class _Face:
    """One class: its stub node, and the C that defines its type."""

    def __init__(self, cls: ast.ClassDef, source: Path) -> None:
        self.cls = cls
        self.text = source.read_text(encoding="utf-8")
        self.mask = DS._code_mask(self.text)
        at = self.mask.index(f"PyTypeObject {cls.name}Type")
        self.type_object = self.text[at : self.mask.index("};", at)]
        self.type_mask = self.mask[at : self.mask.index("};", at)]

    def table(self, field: str) -> "str | None":
        """The array the type object's *field* names."""
        m = re.search(
            rf"\.{field}\s*=\s*(?:\([^)]*\))?\s*&?(\w+)", self.type_mask
        )
        return m.group(1) if m else None

    def rows(self) -> "set[str]":
        """The members the binding defines on this class."""
        out: "set[str]" = set()
        for field, array_re in (
            ("tp_methods", DS._METHODS_RE),
            ("tp_getset", DS._GETSET_RE),
        ):
            name = self.table(field)
            if not name:
                continue
            at = re.search(rf"\b{name}\[\]\s*=", self.mask)
            assert at, (self.cls.name, name)
            end = self.mask.index("};", at.start()) + 2
            part, mask = self.text[:end], self.mask[:end]
            start = self.mask.rindex("static", 0, at.start())
            out |= set(DS._doc_slots(part[start:], mask[start:], array_re))
        if self.table("tp_iter"):
            out.add("__iter__")
        if self.table("tp_as_async"):
            out.add("__aiter__")
        return out

    def members(self) -> "set[str]":
        """The members the stub declares; `__init__` is `tp_init`'s."""
        return {
            f.name
            for f in self.cls.body
            if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
        } - {"__init__"}

    def parsed(self, method: str) -> "set[str]":
        """The names the binding parses for *method*."""
        at = self.mask.index(f"\n{self.cls.name}_{method}({self.cls.name}")
        body = self.mask[at : self.mask.index("\n}", at)]
        raw = self.text[at : at + len(body)]
        kw = re.search(r"kwlist\[\]\s*=\s*\{([^}]*)\}", body)
        if kw:
            return set(re.findall(r'"(\w+)"', raw[kw.start(1) : kw.end(1)]))
        call = re.search(r"PyArg_ParseTuple\(args,[^;]*;", body)
        if not call:
            return set()
        return {
            n.removesuffix("_obj")
            for n in re.findall(r"&(\w+)", call.group(0))
        }

    def declared(self, method: str) -> "set[str]":
        """The parameter names the stub declares for *method*."""
        for f in self.cls.body:
            if isinstance(f, ast.FunctionDef) and f.name == method:
                a = f.args
                return {
                    x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]
                } - {"self"}
        raise AssertionError((self.cls.name, method))


def _faces(root: Path) -> "dict[str, _Face]":
    """Every class every stub declares, paired with its type's source."""
    sources: "dict[str, Path]" = {}
    for c_file in sorted((root / "native" / "src").rglob("*_ext*.c")):
        code = DS._code_mask(c_file.read_text(encoding="utf-8"))
        for name in re.findall(r"PyTypeObject (\w+)Type\s*=", code):
            sources[name] = c_file
    out: "dict[str, _Face]" = {}
    for pyi in sorted((root / "src").rglob("*.pyi")):
        for node in ast.parse(pyi.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.ClassDef) and node.name in sources:
                out[node.name] = _Face(node, sources[node.name])
    return out


def test_the_fixture_has_every_shape(project: Path) -> None:
    assert set(_faces(project)) == (
        VIEWS_OWN_CTOR | VIEWS_INHERITING | PARENTS
    )
    cfg = C.load(project)
    assert {v["class_name"] for v in C.views(cfg, "rc")} == {
        "Own", "Inh", "Far", "FarInh", "Over",
    }  # fmt: skip


def test_every_binding_row_is_a_stub_member_and_back(project: Path) -> None:
    wrong = {
        name: {
            "binding only": sorted(face.rows() - face.members()),
            "stub only": sorted(face.members() - face.rows()),
        }
        for name, face in _faces(project).items()
        if face.rows() != face.members()
    }
    assert not wrong, wrong


def test_the_rows_read_are_the_accessors(project: Path) -> None:
    """The reader is armed: it finds the members the gap was about."""
    faces = _faces(project)
    for name in ("Rc", "Own", "Far", "Inh"):
        assert {"get_gain", "set_n", "get_taps_view"} <= faces[name].rows()
    assert "hidden" not in faces["Over"].rows()
    assert "__iter__" in faces["Rc"].rows()
    assert {"added", "tweak", "only", "get_state"} <= faces["Over"].rows()


def test_step_takes_what_the_binding_parses(project: Path) -> None:
    faces = _faces(project)
    wrong = {
        (name, method): (face.parsed(method), face.declared(method))
        for name, face in faces.items()
        for method in ("step", "steps")
        if face.parsed(method) != face.declared(method)
    }
    assert not wrong, wrong
    assert "gain" in faces["Own"].parsed("step")
    assert "gain" in faces["Own"].parsed("steps")


def _doctests(doc: str) -> "list[str]":
    return [ln.strip() for ln in doc.splitlines() if ">>>" in ln]


def test_the_class_examples_agree(project: Path) -> None:
    for name, face in _faces(project).items():
        if name not in VIEWS_OWN_CTOR | VIEWS_INHERITING:
            continue
        runtime = (
            "".join(
                DS._STR_LIT_RE.findall(
                    DS._tp_doc_span(face.type_object, face.type_mask)[2]
                )
            )
            .encode("utf-8")
            .decode("unicode_escape")
        )
        stub = ast.get_docstring(face.cls) or ""
        assert _doctests(stub) == _doctests(runtime), (name, stub, runtime)


def test_a_view_claims_no_state(project: Path) -> None:
    """jm did not write a view's constructor, so it cannot say what it leaves.

    Whether the view declares its own ``init_params`` or takes its parent's
    (gh-2959). The parent, whose constructor jm writes, keeps its lines.
    """
    faces = _faces(project)
    for name in VIEWS_OWN_CTOR | VIEWS_INHERITING:
        doc = ast.get_docstring(faces[name].cls) or ""
        assert not [ln for ln in _doctests(doc) if ".get_" in ln], (name, doc)
    parent = ast.get_docstring(faces["Rc"].cls) or ""
    assert ">>> obj.get_gain()" in _doctests(parent), parent


def test_status_is_clean(project: Path) -> None:
    r = run_cli("status", "--check", cwd=project)
    assert r.returncode == 0, r.stdout + r.stderr
