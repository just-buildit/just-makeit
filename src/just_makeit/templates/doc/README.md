# <<project>>

TODO: describe your project.

## Requirements

- Python <<python_floor>>+
<<readme_requirements>>
- NumPy (installed automatically by `make` if missing)

Install the system build dependencies `bootstrap.toml` lists with
[jrx](https://just-buildit.github.io/just-runit/just-runit/#getting-just-runit)
0.19.0 or newer (one line installs it, or upgrades an older `jbx`), which
picks your OS's package manager:

```bash
jrx install-deps -g dev
```

## Quickstart

Build the extension in place, then install the package in editable mode:

```bash
make                     # compiles the extension into src/<<package>>/
pip install -e .         # points Python at src/; compiles nothing
```

`make` builds against the project's `.venv` when it has one, otherwise the
first `python` on `PATH`; `PYTHON=/path/to/python` picks another. Re-run
`make` after any C change; Python edits take effect immediately.

## Development build

```bash
make                     # <<readme_make_builds>>
make test                # <<readme_c_tests>> + <<py_test_label>>
```

## Package

```bash
pip wheel . --no-deps -w dist     # wheel -> dist/
```

`pyproject.toml` names just-buildit as the PEP 517 build backend, which runs
`make just-build`, so any frontend builds the wheel.<<readme_jm_build>>

The wheel is then repaired through `uvx`, so `uv` must be on `PATH`. It runs
`delocate` on macOS<<readme_repair_windows>> and `auditwheel` on Linux, which
also needs `patchelf`: `bootstrap.toml` lists it in every Linux dev group, so
`jrx install-deps -g dev` above installs it. To skip the repair, set
`repair = false` under `[tool.just-buildit]` in `pyproject.toml`.
