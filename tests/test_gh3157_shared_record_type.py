"""gh-3157: one record, one Python class, whichever module returns it.

Two modules returning one C struct each built a class of their own, both
reporting the name ``record_module`` gave them, so ``isinstance`` across the
modules was false. ``record_module`` naming another module of the project
that defines the record now means that module's class.

The compiled project below has every binding a record can come out of: an
object's method, a module function (gh-2755) and a standalone object, all
three returning the record module ``ber`` defines.
"""

from __future__ import annotations

import copy
import subprocess
import sys
from pathlib import Path

import pytest
from _jmrun import run_cli
from test_gh2755_function_single_record import _SKIP

from just_makeit import _config as C
from _cmake import PYTHON3_ARG

STRUCT = """\
#ifndef RATE_T_DEFINED
#define RATE_T_DEFINED
/** A counted rate. */
typedef struct {
  double p_hat; /**< The estimate. */
  size_t errors;
} rate_t;
#endif

"""

ROW = """\
name = "{name}"
single = true
return_type = "rate_t"
record_name = "RateInterval"
{where}result_fields = [
  {{ name = "p_hat", type = "double" }},
  {{ name = "errors", type = "size_t" }},
]
"""
FROM_BER = 'record_module = "p.ber"\n'


def _row(name: str, where: str = FROM_BER) -> str:
    return ROW.format(name=name, where=where)


#: `acq` and `alone` sort before `ber`, so a replay reaches a binding that
#: imports the record before the one that defines it.
FRAGMENT = f"""\
[module.acq]
objects = []

[[module.acq.functions]]
{_row("scan")}
[module.ber]
objects = ["meter"]

[[meter.methods]]
{_row("ber", "")}
[[meter.methods]]
{_row("lock", "").replace("RateInterval", "Lock")}
[module.wfm]
objects = ["reader"]

[[reader.methods]]
{_row("fer")}
[[reader.methods]]
{_row("ser")}
[alone]

[[alone.methods]]
{_row("rate")}
"""


def _cfg() -> dict:
    """The manifest `FRAGMENT` describes, as the readers see it."""
    row = {
        "single": True,
        "return_type": "rate_t",
        "record_name": "RateInterval",
        "result_fields": [
            {"name": "p_hat", "type": "double"},
            {"name": "errors", "type": "size_t"},
        ],
    }
    away = {**row, "record_module": "p.ber"}
    return copy.deepcopy(
        {
            "project": {"name": "p"},
            "module": {
                "ber": {"objects": ["meter"]},
                "wfm": {"objects": ["reader"]},
            },
            "meter": {"methods": [{"name": "ber", **row}]},
            "reader": {"methods": [{"name": "fer", **away}]},
        }
    )


@pytest.fixture(scope="module")
def applied(tmp_path_factory):
    base = tmp_path_factory.mktemp("gh3157")
    assert run_cli("new", "p", "--no-c-prefix", cwd=base).returncode == 0
    dest = base / "p"
    frag = base / "frag.toml"
    frag.write_text(FRAGMENT, encoding="utf-8")
    r = run_cli("apply", str(frag), cwd=dest)
    assert r.returncode == 0, r.stdout + r.stderr
    for name in ("acq", "meter", "reader", "alone"):
        header = dest / f"native/inc/p/{name}/{name}_core.h"
        text = header.read_text("utf-8")
        head, sep, tail = text.partition('extern "C" {\n')
        assert sep, text
        head2, sep2, tail2 = tail.partition("#endif\n")
        header.write_text(head + sep + head2 + sep2 + STRUCT + tail2, "utf-8")
    return dest


@pytest.fixture(scope="module")
def built(applied):
    if _SKIP:
        pytest.skip(_SKIP)
    build = applied / "build"
    for cmd in (
        ["cmake", "-S", str(applied), "-B", str(build), PYTHON3_ARG],
        ["cmake", "--build", str(build), "-j", "4"],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, f"{cmd[:2]}:\n{r.stdout}\n{r.stderr}"
    return applied


def _py(dest: Path, code: str) -> str:
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=dest / "src",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout.strip()


# -- compiled -------------------------------------------------------------


@pytest.mark.parametrize("first", ["acq", "ber", "wfm", "alone"])
def test_every_binding_returns_the_one_class(built, first):
    """Whichever module a program imports first."""
    out = _py(
        built,
        f"import p.{first}\n"
        "from p.acq import scan\n"
        "from p.ber import Meter, RateInterval\n"
        "from p.wfm import Reader\n"
        "from p.alone import Alone\n"
        "rs = [scan(), Meter().ber(), Reader().fer(), Reader().ser(),"
        " Alone().rate()]\n"
        "print([type(r) is RateInterval for r in rs])\n"
        "print(RateInterval.__module__, RateInterval._fields"
        " if hasattr(RateInterval, '_fields') else rs[0].n_fields)\n",
    )
    assert out.splitlines() == [str([True] * 5), "p.ber 2"]


def test_every_module_publishes_the_same_object(built):
    out = _py(
        built,
        "import p.acq, p.ber, p.wfm, p.alone\n"
        "print(len({id(m.RateInterval) for m in"
        " (p.acq, p.ber, p.wfm, p.alone)}))\n",
    )
    assert out == "1"


def test_the_shared_type_outlives_its_modules_references(built):
    """Each binding owns a reference: dropping one frees nothing."""
    out = _py(
        built,
        "import gc, p.wfm, p.wfm.wfm as w, p.ber, p.ber.ber as b\n"
        "for m in (p.wfm, w, p.ber, b):\n"
        "    del m.RateInterval\n"
        "gc.collect()\n"
        "r = [w.Reader().fer() for _ in range(1000)]\n"
        "print(r[-1].errors, b.Meter().ber().errors)\n",
    )
    assert out == "0 0"


def test_a_stale_defining_module_is_refused_not_written_past(built):
    """A `ber` built from an older manifest, with fewer fields."""
    out = _py(
        built,
        "import sys, types, time, p\n"
        "import p.ber.ber as b\n"
        "fake = types.ModuleType('p.ber.ber')\n"
        "sys.modules['p.ber.ber'] = fake\n"
        "for typ in (time.struct_time, int, 3):\n"
        "    fake.RateInterval = typ\n"
        "    try:\n"
        "        import p.wfm\n"
        "    except ImportError as e:\n"
        "        print('rebuild both' in str(e))\n",
    )
    assert out.splitlines() == ["True"] * 3


# -- the generated text ---------------------------------------------------


def test_only_the_defining_module_creates_the_type(applied):
    src = applied / "native/src"
    made = {
        name: (src / f).read_text("utf-8").count("PyInit_")
        and "_type = PyStructSequence_NewType("
        in (src / f).read_text("utf-8").split("PyInit_")[1]
        for name, f in {
            "acq": "acq/acq_ext.c",
            "ber": "ber/ber_ext.c",
            "wfm": "wfm/wfm_ext.c",
            "alone": "alone/alone_ext.c",
        }.items()
    }
    assert made == {"acq": False, "ber": True, "wfm": False, "alone": False}


def test_the_stubs_import_the_class(applied):
    line = "from p.ber import RateInterval as RateInterval"
    for f in ("acq/acq.pyi", "wfm/wfm.pyi", "alone.pyi"):
        text = (applied / "src/p" / f).read_text("utf-8")
        assert text.splitlines().count(line) == 1, text
        assert "class RateInterval" not in text, text
    ber = (applied / "src/p/ber/ber.pyi").read_text("utf-8")
    assert "class RateInterval(" in ber and line not in ber


def test_the_project_is_settled(applied):
    """`apply` again and `status` agree with what the first apply wrote."""
    r = run_cli("apply", cwd=applied)
    assert r.returncode == 0, r.stdout + r.stderr
    r = run_cli("status", "--check", cwd=applied)
    assert r.returncode == 0, r.stdout + r.stderr


# -- which records are shared --------------------------------------------


def test_a_record_module_that_defines_nothing_only_names():
    """The project's root, another project, this module: the name alone."""
    for where in ("p", "other.pkg", "p.wfm", "p.nope", ""):
        cfg = _cfg()
        cfg["reader"]["methods"][0]["record_module"] = where
        assert C.record_imports(cfg, "wfm") == {}, where
    cfg = _cfg()
    cfg["meter"]["methods"][0]["record_name"] = "Other"
    assert C.record_imports(cfg, "wfm") == {}


def test_one_row_decides_for_its_module():
    """A `.so` holds one type per name, whichever row is rendered first."""
    cfg = _cfg()
    rows = cfg["reader"]["methods"]
    rows.insert(0, {**rows[0], "name": "local", "record_module": ""})
    assert set(C.record_imports(cfg, "wfm")) == {"RateInterval"}


def test_the_defining_module_is_found_by_its_package():
    cfg = _cfg()
    cfg["module"]["ber"]["package"] = "stats"
    assert C.record_imports(cfg, "wfm") == {}
    cfg["reader"]["methods"][0]["record_module"] = "p.stats"
    got = C.record_imports(cfg, "wfm")["RateInterval"]
    assert got == ("p.stats", "p.stats.ber")


# -- refusals -------------------------------------------------------------


def test_fields_that_differ_are_refused_at_load():
    assert C.function_record_errors(_cfg()) == []
    cfg = _cfg()
    row = cfg["reader"]["methods"][0]
    row["result_fields"] = row["result_fields"][:1]
    (err,) = C.function_record_errors(cfg)
    assert err.startswith("[module.wfm] record 'RateInterval' is p.ber's")
    assert "p_hat:double, errors:size_t" in err


def test_modules_that_need_each_other_are_refused():
    cfg = _cfg()
    back = {
        **cfg["meter"]["methods"][0],
        "name": "back",
        "record_name": "Frame",
    }
    cfg["reader"]["methods"].append(back)
    cfg["meter"]["methods"].append({**back, "record_module": "p.wfm"})
    (err,) = C.function_record_errors(cfg)
    assert "[module.ber] -> [module.wfm] -> [module.ber]" in err


@pytest.mark.parametrize("verb", ["method", "function"])
def test_the_command_refuses_before_it_writes(applied, verb):
    before = {
        p: p.read_bytes()
        for p in applied.rglob("*")
        if p.is_file() and "build" not in p.relative_to(applied).parts[:1]
    }
    where = (
        ["method", "reader", "bad"]
        if verb == "method"
        else ["function", "bad", "--module", "acq"]
    )
    # `Lock`, which only `ber` publishes: a name the target module holds
    # already is refused by the older one-name-one-shape check instead.
    r = run_cli(
        *where,
        "--return-type",
        "rate_t",
        "--single",
        "--record-name",
        "Lock",
        "--record-module",
        "p.ber",
        "--result-field",
        "p_hat:double",
        cwd=applied,
    )
    assert r.returncode == 1, r.stdout + r.stderr
    assert "record 'Lock' is p.ber's (record_module)" in r.stderr, r.stderr
    after = {p: p.read_bytes() for p in before}
    assert after == before


def test_script_carries_the_defining_module(applied):
    """`jm script` names it on every row that takes the type from there."""
    r = run_cli("script", cwd=applied)
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("--record-module p.ber") == 4, r.stdout
