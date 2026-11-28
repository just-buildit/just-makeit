#!/usr/bin/env python3
"""Hold the nco_tone example's doppler pin within MAX_LAG of doppler's latest.

`_DOPPLER_VERSION` is what a local run downloads when doppler's release list
cannot be reached; CI's `examples` job downloads doppler's *latest* release
instead, deliberately -- the example is worth more exercising current doppler
than frozen against an old one. The two paths agree only while the pin tracks
the latest release, and a stale pin means an offline run builds against a
doppler CI no longer tests.

**A ratchet, not a currency gate (gh-2920).** This was advisory: it printed
BEHIND on every `make lint` and exited 0, and the pin sat 29 minor releases
behind (0.58.0 against v0.87.0) while saying so. A sighting nobody acts on is
not a guard. It now fails once the pin lags latest by more than `MAX_LAG`
minor releases -- the one statement of how far behind is allowed.

Why a lag and not equality: the pin drifts because a *different* repository
published, not because of the change being linted. Measured 2026-08-30,
doppler shipped five releases in thirty days, so `pin == latest` would
redden this repo roughly weekly over someone else's cadence -- the
`standard-check` shape. `MAX_LAG` is that cadence's headroom: about two
months of doppler releases between bumps, after which `make lint` goes red
and names the bump. A pin AHEAD of latest (an unpublished tag, a yanked
release) is never a failure.

Unreachable network is not a failure either: being offline is not evidence
the pin is stale. It says so and exits 0 -- the one thing this must never do
is print nothing and look like a pass. A pin it cannot find IS a failure: the
check has lost its subject, and passing then would be passing on nothing.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PIN_FILE = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "just_makeit"
    / "examples"
    / "nco_tone"
    / "test.py"
)
LATEST_URL = "https://api.github.com/repos/doppler-dsp/doppler/releases/latest"
_PIN_RE = re.compile(r'^_DOPPLER_VERSION\s*=\s*"([^"]+)"', re.MULTILINE)
TIMEOUT_S = 10

#: How many doppler MINOR releases the pin may lag the latest before `make
#: lint` fails (gh-2920). The one source: the message, the tests and the
#: pin's own comment read it from here. Lowering it is always allowed;
#: raising it is giving the pin room to rot, and needs a reason in the PR.
MAX_LAG = 10


def _example():
    """The nco_tone example module, loaded by path.

    It is example payload rather than importable library code, so it is loaded
    the way the example runner loads it.
    """
    import importlib.util as u

    # The example imports `just_makeit` at module scope, and `make lint` runs
    # this with a bare `python3` where the package is not installed. The repo's
    # own `src/` is right here, so put it on the path rather than making the
    # gate depend on an install -- CI caught this as
    # `ModuleNotFoundError: No module named 'just_makeit'`, which a local run
    # with an editable install cannot reproduce.
    src = str(PIN_FILE.parents[3])
    if src not in sys.path:
        sys.path.insert(0, src)
    spec = u.spec_from_file_location("_nco_tone_example", PIN_FILE)
    mod = u.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read_pin(path: Path = PIN_FILE) -> str | None:
    """The pinned version, or None when the constant is gone or renamed."""
    if not path.is_file():
        return None
    m = _PIN_RE.search(path.read_text(encoding="utf-8"))
    return m.group(1) if m else None


def latest_release(url: str = LATEST_URL) -> str | None:
    """doppler's latest release tag without the leading ``v``, or None.

    **Delegates to the example**, which is the one implementation. This script
    already reads `_DOPPLER_VERSION` out of that file; the resolver flows the
    same direction. It lives there rather than here because the example must
    run standalone — it ships in the package and `scripts/` does not, so a copy
    here would be the second implementation of a primitive, and those drift.
    """
    return _example().latest_release(url)


def _key(v: str) -> tuple:
    """A comparable version key; unparseable parts sort as 0."""
    return tuple(int(p) if p.isdigit() else 0 for p in v.split("."))


def lag(pin: str, latest: str) -> "int | None":
    """How many minor releases *pin* is behind *latest*: 0 when it is
    current or ahead, ``None`` when a MAJOR release lies between them (no
    count of minors measures that, and it is always past `MAX_LAG`).

    >>> lag("0.58.0", "0.87.0"), lag("0.87.1", "0.87.0"), lag("0.9.0", "1.0.0")
    (29, 0, None)
    """
    p, q = _key(pin), _key(latest)
    if p >= q:
        return 0
    if p[:1] != q[:1]:
        return None
    return (q[1] if len(q) > 1 else 0) - (p[1] if len(p) > 1 else 0)


def main() -> int:
    pin = read_pin()
    if pin is None:
        # The check losing its subject: a renamed constant would otherwise
        # make this pass on nothing, forever.
        print(
            "doppler-pin-check: no _DOPPLER_VERSION found in "
            f"{PIN_FILE.name} -- the pin moved or was renamed; "
            "update scripts/check_doppler_pin.py"
        )
        return 1

    latest = latest_release()
    if latest is None:
        print(
            f"doppler-pin-check: pin {pin}; could not reach the GitHub "
            "releases API, so currency is unknown (offline or rate-limited)"
        )
        return 0

    behind = lag(pin, latest)
    if behind == 0:
        print(f"doppler-pin-check: pin {pin} is current (latest v{latest})")
        return 0
    if behind is not None and behind <= MAX_LAG:
        print(
            f"doppler-pin-check: pin {pin}, latest v{latest} -- {behind} "
            f"minor release(s) behind, within MAX_LAG = {MAX_LAG}. Bump "
            "_DOPPLER_VERSION in src/just_makeit/examples/nco_tone/test.py "
            "before it passes that."
        )
        return 0
    what = (
        "a major release behind"
        if behind is None
        else f"{behind} minor releases behind"
    )
    print(
        f"doppler-pin-check: pin {pin}, latest v{latest} -- {what}, past "
        f"MAX_LAG = {MAX_LAG}.\n"
        "  CI builds the example against doppler's latest, so an offline run "
        "now builds\n"
        "  against a doppler CI no longer tests. Bump _DOPPLER_VERSION in\n"
        f"  src/just_makeit/examples/nco_tone/test.py to {latest}."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
