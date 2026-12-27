#!/usr/bin/env bash
# Bootstrap installer for just-makeit — no uv, no pre-existing tools required.
#
# ── Recommended: source into the current shell so the venv activates immediately
#
#   . <(curl -fsSL https://just-buildit.github.io/just-makeit/install.sh)
#
# ── As a child -- `jrx just-makeit:install`, `bash install.sh`, a pipe:
#
#   curl -fsSL https://just-buildit.github.io/just-makeit/install.sh | bash
#
#   jm and the other commands are symlinked into ~/.local/bin instead of the
#   venv being activated (an activation would die with the child); see 7.
#
# ── Where the venv goes (`_jm_where`, the one place this is decided)
#
#   In a project root -- the current directory holds pyproject.toml or
#   just-makeit.toml -- into that project's ./.venv, and nothing is linked
#   into ~/.local/bin: jm is on PATH whenever the project's venv is.
#   Anywhere else, into the per-user venv under
#   ${XDG_DATA_HOME:-~/.local/share}/just-makeit/, linked into
#   ~/.local/bin. Never a temporary directory: the venv is the jm you come
#   back to, and a link into a /tmp that a reboot emptied finds nothing.
#   A path argument, else $JM_VENV, wins; such a venv is a project's when
#   the directory holding it is a project root, and a per-user one
#   otherwise.
#
# ── Options (append to the command):
#
#   . <(curl -fsSL ...) ~/my-venv     # custom venv path
#   . <(curl -fsSL ...) --check       # report what would change, no writes
#   . <(curl -fsSL ...) --force       # reinstall even if up to date
#
# ── One release, checked (gh-3148)
#
#   JM_VERSION   install this just-makeit, like 1.2.3 (default: the latest)
#   JM_SHA256    install only the wheel with this SHA-256, as PyPI lists it
#
#   Anything else is refused before the venv is touched. The hash is of
#   just-makeit's own wheel; what it depends on comes from the index.
#
# A leading `--` end-of-options separator is accepted and ignored.
#
# ── Sourced, this file runs in the CALLER's shell (gh-2582)
#
# So nothing that can stop runs at the top level here. The install itself is
# `_jm_install`, whose body is a subshell: its `set -euo pipefail`, its
# `exit`s and its variables end with it, and a failure ends the install,
# never the terminal. The top level only parses arguments, calls it,
# activates the venv, and unsets every name this file defined.
# tests/test_gh2582_install_sh_sourced.py sources it in an interactive bash
# and requires the shell to come back unchanged.

# ── Argument parsing ──────────────────────────────────────────────────────────

_jm_check=0
_jm_force=0
_jm_venv=""
_jm_badflag=""

for _jm_arg in "$@"; do
    case "$_jm_arg" in
        --check) _jm_check=1 ;;
        --force) _jm_force=1 ;;
        --)      ;;  # end-of-options separator: ignore (path follows)
        -*)      _jm_badflag="$_jm_arg" ;;
        *)       _jm_venv="$_jm_arg" ;;
    esac
done

# ── Where the venv goes ───────────────────────────────────────────────────────
#
# Prints `project VENV` or `user VENV`, VENV absolute (not resolved): the
# rule the header states, decided here once. install-deps.sh carries a
# byte-identical copy (this file is fetched alone and cannot source it);
# tests/test_gh2601_venv_survives.py holds the copies to each other and
# runs both: no default is ever under a temporary directory.
_jm_where() {
    local venv="${1:-${JM_VENV:-}}" dir
    if [[ -z "$venv" ]]; then
        if [[ -f pyproject.toml || -f just-makeit.toml ]]; then
            venv=".venv"
        else
            venv="${XDG_DATA_HOME:-${HOME}/.local/share}/just-makeit/venv"
        fi
    fi
    [[ "$venv" == /* ]] || venv="${PWD%/}/${venv}"
    while [[ "$venv" == ?*/ ]]; do venv="${venv%/}"; done
    dir="${venv%/*}"
    if [[ -f "${dir:-/}/pyproject.toml" || -f "${dir:-/}/just-makeit.toml" ]]
    then
        printf 'project %s\n' "$venv"
    else
        printf 'user %s\n' "$venv"
    fi
}
read -r _jm_mode _jm_venv < <(_jm_where "$_jm_venv")

# ── Formatting helpers ────────────────────────────────────────────────────────

_tty() { [[ -t 1 ]]; }

info()  { printf '\033[1;34m==> %s\033[0m\n' "$*"; }
ok()    { printf '\033[1;32m    ok\033[0m  %s\n' "$*"; }
skip()  { printf '\033[1;32m    ok\033[0m  %s  \033[2m(already installed)\033[0m\n' "$*"; }
will()  { printf '\033[1;33m  --> \033[0m  %s\n' "$*"; }
warn()  { printf '\033[1;33m warn\033[0m  %s\n' "$*"; }
# Only ever called inside `_jm_install`'s subshell, so `exit` ends the
# install and nothing else.
die()   {
    printf '\033[1;31merror\033[0m  %s\n' "$*" >&2
    exit 1
}

# Spinner: run a command in the background, show dots until it finishes.
# Falls back to plain output when stdout is not a tty (CI, pipe).
_spin() {
    local label="$1"; shift
    if ! _tty; then
        info "$label"
        "$@"
        return
    fi
    "$@" &>/tmp/_jm_spin_out &
    local pid=$!
    local frames='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    local i=0
    printf '\033[1;34m==> \033[0m%s ' "$label"
    while kill -0 "$pid" 2>/dev/null; do
        printf '\033[1;34m%s\033[0m\b' "${frames:$((i % ${#frames})):1}"
        sleep 0.1
        i=$((i + 1))
    done
    wait "$pid" && printf '\033[1;32m✓\033[0m\n' || {
        printf '\033[1;31m✗\033[0m\n'
        cat /tmp/_jm_spin_out >&2
        die "$label failed"
    }
}

# ── System package manager ────────────────────────────────────────────────────

_detect_mgr() {
    if [[ "$(uname)" == "Darwin" ]]; then
        echo "brew"
    elif [[ -f /etc/os-release ]]; then
        . /etc/os-release
        case "${ID:-}" in
            ubuntu|debian|linuxmint|pop)         echo "apt" ;;
            fedora|rhel|centos|rocky|almalinux)
                command -v dnf5 >/dev/null 2>&1 && echo "dnf5" || echo "dnf" ;;
            arch|manjaro|endeavouros)            echo "pacman" ;;
            opensuse*|sles)                      echo "zypper" ;;
            alpine)                              echo "apk" ;;
            *)                                   echo "unknown" ;;
        esac
    else
        echo "unknown"
    fi
}

# Every system dependency found missing, as the report names it. The install
# step, --check's verdict and the unknown-manager hint all read this one
# list, so a dependency checked below cannot be left out of any of them
# (gh-1972). jm's install-deps.sh keeps the same list.
_need() {
    MISSING="${MISSING:+${MISSING}, }$1"
    will "$1  (via ${MGR})"
}

# A copy of install-deps.sh's, which this script is fetched without;
# tests/test_gh1972_installers_patchelf.py runs both copies against stub
# package managers and requires the same commands per manager.
#
# Retries cover only a request that ERRORS; a stalled mirror never errors, so
# without a per-request timeout it hangs the caller's job (gh-1792).
_install_apt()    {
    $SUDO apt-get -o Acquire::Retries=3 \
        -o Acquire::http::Timeout=30 \
        -o Acquire::https::Timeout=30 \
        update -qq \
        && $SUDO apt-get -o Acquire::Retries=3 \
        -o Acquire::http::Timeout=30 \
        -o Acquire::https::Timeout=30 \
        install -y cmake gcc pkg-config patchelf
}
_install_dnf()    { $SUDO "$MGR" install -y cmake gcc pkgconf-pkg-config patchelf; }
_install_pacman() { $SUDO pacman -Syu --noconfirm --needed cmake gcc pkgconf patchelf; }
_install_zypper() { $SUDO zypper install -y cmake gcc pkgconfig patchelf; }
_install_apk()    { $SUDO apk add --no-cache cmake gcc musl-dev pkgconfig patchelf; }
_install_brew() {
    if command -v brew >/dev/null 2>&1; then
        [[ $NEED_CMAKE -eq 1 ]] && brew install cmake
        [[ $NEED_PKG_CONFIG -eq 1 ]] && brew install pkg-config
        command -v cc >/dev/null 2>&1 || warn "No C compiler. Run: xcode-select --install"
    else
        warn "Homebrew not found — install from https://brew.sh"
    fi
}

# ── pip, where Python has none ────────────────────────────────────────────────

# pip for a venv whose Python has no ensurepip: one pip wheel, by an address
# that never changes, run only when it has the SHA-256 PyPI lists for it
# (gh-3148). The newest pip that runs on the oldest Python jm supports; the
# install then upgrades it. install.sh and install-deps.sh carry the same
# copy, since install.sh is fetched alone; tests/test_gh3148_install_checked.py
# holds them to each other.
_JM_PIP_URL="https://files.pythonhosted.org/packages/de/f0/c81e05b613866b76d2d1066490adf1a3dbc4ee9d9c839961c3fc8a6997af/pip-26.0.1-py3-none-any.whl"
_JM_PIP_SHA256="bdb1b08f4274833d62c1aa29e20907365a2ceb950410df15fc9521bad440122b"
_bootstrap_pip() {
    local py="$1" dir whl
    dir="$(mktemp -d)" || die "cannot create a temporary directory"
    whl="${dir}/${_JM_PIP_URL##*/}"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL -o "$whl" "$_JM_PIP_URL" || die "could not download pip"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$whl" "$_JM_PIP_URL" || die "could not download pip"
    else
        die "curl or wget is required to bootstrap pip into the venv."
    fi
    _jm_sha256_is "$py" "$whl" "$_JM_PIP_SHA256" \
        || die "${_JM_PIP_URL} is not the file jm expects; it was not run"
    "$py" -I "${whl}/pip" install --quiet --no-index "$whl" \
        || die "pip did not install into the venv"
    rm -rf "$dir"
}

# Does FILE have this SHA-256? Asked of the venv's Python, which
# is there: macOS has no sha256sum.
_jm_sha256_is() {
    "$1" -I -c 'import hashlib, sys
with open(sys.argv[1], "rb") as f:
    sys.exit(hashlib.sha256(f.read()).hexdigest() != sys.argv[2].lower())' "$2" "$3"
}

# A venv with pip at DIR. ensurepip (bundled pip) is split into a separate
# package on Debian/Ubuntu; where the default venv fails, it is made without
# pip and given one -- no sudo or distro package needed. --clear so a reused
# dir from a different Python is rebuilt clean, not layered into an
# inconsistent venv (mismatched bin/python vs libs).
_make_venv() {
    if ! "$PYTHON" -I -m venv --clear "$1" >/dev/null 2>&1; then
        "$PYTHON" -I -m venv --clear --without-pip "$1"
        _bootstrap_pip "${1}/bin/python"
    fi
}

# ── The install, in a subshell ────────────────────────────────────────────────
#
# Exits 0 when the venv is ready (or, under --check, up to date), non-zero
# otherwise. The parentheses, not braces, are the point: see the header.
_jm_install() (
    set -euo pipefail

    CHECK="$_jm_check"
    FORCE="$_jm_force"
    VENV_DIR="$_jm_venv"
    PYTHON="${PYTHON:-python3}"

    if [[ -n "$_jm_badflag" ]]; then
        printf 'Unknown flag: %s\n' "$_jm_badflag" >&2
        exit 1
    fi

    WANT="${JM_VERSION:-}"
    WANT="${WANT#v}"
    if [[ -n "$WANT" && ! "$WANT" =~ ^[0-9]+(\.[0-9]+)+[a-z0-9.]*$ ]]; then
        die "JM_VERSION=${WANT} is not a version like 1.2.3"
    fi
    WANT_SUM="${JM_SHA256:-}"
    # Set but empty is a hash that got lost (a missing CI variable), not
    # nobody asking for one.
    [[ -z "${JM_SHA256+set}" || -n "$WANT_SUM" ]] || die "JM_SHA256 is empty"
    if [[ -n "$WANT_SUM" && ! "$WANT_SUM" =~ ^[0-9a-fA-F]{64}$ ]]; then
        die "JM_SHA256 is not a SHA-256 (64 hex digits)"
    fi

    # ── 0. Native Windows has its own installer (gh-2601) ─────────────────────

    # Git Bash, MSYS2 and Cygwin all run this script, and none of them is
    # where a Windows build happens: jm builds there with clang-cl from
    # PowerShell, and install.ps1 is the installer for it. Without this the
    # manager read as unknown and the run carried on, checking no compiler.
    case "$(uname)" in
        MINGW*|MSYS*|CYGWIN*)
            die "install.sh does not install on Windows. From PowerShell, run:
    irm https://just-buildit.github.io/just-makeit/install.ps1 | iex" ;;
    esac

    # ── 1. Python version check ───────────────────────────────────────────────

    # The oldest Python just-makeit supports: pyproject.toml's
    # `requires-python`. This script usually runs from a curl pipe, with no
    # pyproject.toml to read, so the floor is written here once and every
    # check and message below reads it. tests/test_gh1916_install_sh_floor.py
    # runs this script at the floor and just below it, so the two cannot
    # drift apart (gh-1916).
    PY_FLOOR="3.9"
    PY_FLOOR_MAJOR="${PY_FLOOR%%.*}"
    PY_FLOOR_MINOR="${PY_FLOOR#*.}"

    if ! command -v "$PYTHON" >/dev/null 2>&1; then
        die "Python not found. Install Python ${PY_FLOOR}+ and re-run."
    fi

    # -I, here and at every other call: without it Python imports from the
    # current folder first, and that may be a cloned project with a json.py
    # or a hashlib.py of its own (gh-3148).
    PY_VERSION=$("$PYTHON" -I -c 'import sys; print("%d.%d" % sys.version_info[:2])')
    PY_MINOR=$("$PYTHON" -I -c 'import sys; print(sys.version_info[1])')
    PY_MAJOR=$("$PYTHON" -I -c 'import sys; print(sys.version_info[0])')

    if [[ "$PY_MAJOR" -lt "$PY_FLOOR_MAJOR" \
            || ("$PY_MAJOR" -eq "$PY_FLOOR_MAJOR" \
                && "$PY_MINOR" -lt "$PY_FLOOR_MINOR") ]]; then
        die "Python $PY_VERSION found, but ${PY_FLOOR}+ is required."
    fi

    ok "Python $PY_VERSION"

    # ── 2. System dependencies ────────────────────────────────────────────────

    MGR="$(_detect_mgr)"
    NEED_CMAKE=0
    NEED_PKG_CONFIG=0
    MISSING=""

    if command -v cmake >/dev/null 2>&1; then
        skip "cmake $(cmake --version | sed -n 1p | awk '{print $3}')"
    else
        NEED_CMAKE=1
        _need cmake
    fi

    if command -v cc >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1 \
            || command -v clang >/dev/null 2>&1; then
        skip "C compiler ($(command -v gcc 2>/dev/null || command -v clang 2>/dev/null || command -v cc 2>/dev/null))"
    else
        _need "C compiler"
    fi

    # CMake's FindPkgConfig runs pkg-config to configure a project that
    # declares `[project] pkg_modules`, and a C consumer reads an installed
    # library's .pc through it (gh-1994). Probed by that name alone, not as
    # pkgconf: CMake 3.16, a generated project's floor, searches for no
    # other, and every manager's package below provides it.
    if command -v pkg-config >/dev/null 2>&1; then
        skip "pkg-config ($(command -v pkg-config))"
    else
        NEED_PKG_CONFIG=1
        _need pkg-config
    fi

    # auditwheel needs patchelf to repair a Linux wheel (`just-makeit build`,
    # `pip wheel .`); delocate repairs a macOS one without it (gh-1972).
    if [[ "$(uname)" == "Linux" ]]; then
        if command -v patchelf >/dev/null 2>&1; then
            skip "patchelf ($(command -v patchelf))"
        else
            _need patchelf
        fi
    fi

    # ── 3. Check if just-makeit is already current in the venv ────────────────

    JM_CURRENT=0
    if [[ $FORCE -eq 0 && -x "${VENV_DIR}/bin/python" ]]; then
        _installed=$("${VENV_DIR}/bin/python" -I -c \
            'from importlib.metadata import version; print(version("just-makeit"))' 2>/dev/null || true)
        # `pip index versions` opens with `just-makeit (X.Y.Z)`. POSIX sed,
        # not `grep -oP`: BSD grep (macOS) and busybox grep (Alpine) have no
        # -P, so the version read back empty there and just-makeit was never
        # current (gh-1993).
        _latest="$WANT"
        # With only a hash, any version will do: the hash is what says.
        [[ -n "$WANT_SUM" && -z "$WANT" ]] && _latest="$_installed"
        [[ -n "$_latest" ]] || _latest=$(pip index versions just-makeit 2>/dev/null \
            | sed -n 's/^just-makeit (\([0-9.]*\)).*/\1/p' | sed -n 1p || true)
        # The wheel it was installed from, by pip's own record. An install
        # or upgrade from an index leaves none, and so is not current.
        _sum=""
        [[ -z "$WANT_SUM" ]] || _sum=$("${VENV_DIR}/bin/python" -I -c '
import json, sys
from importlib.metadata import distribution
url = distribution("just-makeit").read_text("direct_url.json")
info = json.loads(url)["archive_info"]
# The key is `hashes` now; an older pip writes only `hash`.
have = info.get("hashes", {}).get("sha256") or info["hash"].split("=")[1]
if have == sys.argv[1].lower():
    print(sys.argv[1])
' "$WANT_SUM" 2>/dev/null || true)
        if [[ -n "$_installed" && "$_installed" == "$_latest" \
                && ( -z "$WANT_SUM" || "$_sum" == "$WANT_SUM" ) ]]; then
            JM_CURRENT=1
            skip "just-makeit ${_installed} in ${VENV_DIR}"
        else
            [[ -n "$WANT" || -z "$WANT_SUM" ]] || _latest="the one JM_SHA256 names"
            will "just-makeit ${_installed:-not installed} → ${_latest:-latest}  (${VENV_DIR})"
        fi
    else
        will "just-makeit  (${VENV_DIR})"
    fi

    # ── 4. --check: report and exit ───────────────────────────────────────────

    if [[ $CHECK -eq 1 ]]; then
        if [[ -n "$MISSING" || $JM_CURRENT -eq 0 ]]; then
            printf '\nRun without --check to install.\n'
            exit 1
        fi
        printf '\nEverything is up to date.\n'
        exit 0
    fi

    # ── 5. Install missing system deps ────────────────────────────────────────

    SUDO=""
    if [[ "$(id -u)" -ne 0 ]]; then SUDO="sudo"; fi

    if [[ -n "$MISSING" ]]; then
        case "$MGR" in
            apt)      _spin "apt" _install_apt ;;
            dnf|dnf5) _spin "${MGR}" _install_dnf ;;
            pacman)   _spin "pacman" _install_pacman ;;
            zypper)   _spin "zypper" _install_zypper ;;
            apk)      _spin "apk" _install_apk ;;
            brew)     _install_brew ;;
            *)        warn "Unknown package manager — install these manually: ${MISSING}." ;;
        esac
    fi

    # ── 6. Create venv + install just-makeit ──────────────────────────────────

    if [[ $JM_CURRENT -eq 0 ]]; then
        # Before the venv is touched: a release that is not there, or a wheel
        # that is refused, leaves it as it was. pip is a venv of its own,
        # since the system's Python may have none.
        SPEC="just-makeit${WANT:+==${WANT}}"
        TMP=""
        if [[ -n "${WANT}${WANT_SUM}" ]]; then
            TMP="$(mktemp -d)" || die "cannot create a temporary directory"
            trap 'rm -rf "$TMP"' EXIT
            _make_venv "${TMP}/venv"
            "${TMP}/venv/bin/python" -I -m pip download --quiet --no-deps \
                --only-binary=:all: --disable-pip-version-check \
                -d "${TMP}/wheel" "$SPEC" \
                || die "could not download ${SPEC}; nothing was installed"
        fi
        if [[ -n "$WANT_SUM" ]]; then
            SPEC="$(printf '%s\n' "${TMP}"/wheel/just_makeit-*.whl)"
            _jm_sha256_is "$PYTHON" "$SPEC" "$WANT_SUM" \
                || die "${SPEC##*/} is not the file JM_SHA256 names; nothing was installed"
            ok "SHA-256 of ${SPEC##*/} matches"
            # As a URL with its hash, so that every pip records the hash (one
            # from before 2023 does so for no other) and checks it itself.
            SPEC="$("$PYTHON" -I -c 'import pathlib, sys
print(pathlib.Path(sys.argv[1]).as_uri() + "#sha256=" + sys.argv[2].lower())' \
                "$SPEC" "$WANT_SUM")"
        fi

        _setup_venv() {
            _make_venv "$VENV_DIR"
            "${VENV_DIR}/bin/pip" install --quiet --upgrade pip
            "${VENV_DIR}/bin/pip" install --quiet numpy
            "${VENV_DIR}/bin/pip" install --quiet --upgrade "$SPEC"
        }
        _spin "Setting up venv at ${VENV_DIR}" _setup_venv

        VENV_PYTHON="${VENV_DIR}/bin/python"
        # Verify the installs actually import — a pip that "succeeds" into a
        # mismatched tree would otherwise be reported ok with an empty
        # version.
        _np=$("$VENV_PYTHON" -I -c 'import numpy; print(numpy.__version__)' 2>/dev/null) \
            || die "numpy did not install into ${VENV_DIR}"
        ok "numpy ${_np}"
        _jm=$("$VENV_PYTHON" -I -c \
            'from importlib.metadata import version; print(version("just-makeit"))' \
            2>/dev/null) || die "just-makeit did not install into ${VENV_DIR}"
        ok "just-makeit ${_jm}"
    fi
)

# ── 7. Link jm into ~/.local/bin when this shell is not the user's ────────────
#
# Run as a child -- `jrx just-makeit:install` (which sources this file into a
# throwaway `bash -c`), `bash install.sh`, a pipe -- an activated venv dies
# with the child, so "activated" would be false. Instead each console script
# the installed just-makeit declares (read from its entry points, not listed
# here) is symlinked into ~/.local/bin, the directory jrx's own get-jb.sh
# installs into, pointing at the venv's bin so a re-run's upgrade is picked
# up. A name there that is not a symlink into a jm venv is never replaced:
# it is named, and the rest are linked. Under the jrx shell function
# (JB_CALLER_APPLIES=1) a `path ~/.local/bin` line in its reload marker
# puts the directory on the caller's PATH when this exits. jm is called
# ready only when it was linked AND the caller will find it: the directory
# is on PATH, or jrx applies it. Whenever it is not on PATH, `jrx
# update-path` (persists it) and the plain `export PATH=...` are printed.
# Only an interactive shell that sourced this file activates the venv
# instead (gh-2601). tests/test_gh2601_install_sh_links.py runs each case.
_jm_link() (
    set -euo pipefail
    local venv bin py names name target dest old linked=0 jm_ok=0
    # Absolute and physical, so every link resolves from any cwd. The
    # redirect: an exported CDPATH makes `cd` print the directory it found,
    # which would become a second line of the path. (_jm_where already
    # hands an absolute path, which CDPATH never searches; this keeps the
    # function right on its own.)
    venv="$(cd -P -- "$1" >/dev/null && pwd -P)"
    bin="${HOME}/.local/bin"
    py="${venv}/bin/python"
    names=$("$py" -I -c 'from importlib.metadata import distribution as d
for e in d("just-makeit").entry_points:
    if e.group == "console_scripts":
        print(e.name)' 2>/dev/null || true)
    local wanted=()
    for name in $names; do
        [[ -x "${venv}/bin/${name}" ]] && wanted+=("$name")
    done
    if [[ ${#wanted[@]} -eq 0 ]]; then
        warn "no console scripts found in ${venv}/bin; nothing linked"
        return 0
    fi
    mkdir -p "$bin"
    for name in "${wanted[@]}"; do
        target="${venv}/bin/${name}"
        dest="${bin}/${name}"
        if [[ -L "$dest" ]]; then
            old="$(readlink "$dest")"
            # A relative target is relative to the link's own directory,
            # not to this script's cwd.
            [[ "$old" == /* ]] || old="${bin}/${old}"
            # Replaced when it is this link already, or a link into a jm
            # venv (its directory's python has just-makeit), or a link of
            # jm's shape (<venv>/bin/<name>) whose venv is gone: the
            # recovery path after a reboot emptied a temporary venv.
            if [[ "$old" != "$target" ]] && ! "${old%/*}/python" -I -c \
                'from importlib.metadata import version; version("just-makeit")' \
                >/dev/null 2>&1 \
                && ! [[ ! -e "$old" && "$old" == */bin/"$name" ]]; then
                warn "${dest} links to ${old}, not a jm venv; left as it is"
                continue
            fi
        elif [[ -e "$dest" ]]; then
            warn "${dest} exists and is not a link jm made; left as it is"
            continue
        fi
        ln -sfn "$target" "$dest"
        linked=$((linked + 1))
        [[ "$name" == jm ]] && jm_ok=1
    done
    ok "${linked} command(s) linked into ${bin} (-> ${venv}/bin)"
    printf '\n'
    if [[ $jm_ok -eq 0 ]]; then
        warn "jm was not linked (see above), so it is not ready on PATH."
        warn "Run it as ${venv}/bin/jm, or move that file and re-run."
        return 0
    fi
    local applied=0
    _jm_mark "$bin" && applied=1
    if [[ ":${PATH}:" == *":${bin}:"* ]]; then
        info "jm is linked into ${bin}, on PATH — just-makeit is ready:"
        printf '\n    jm new my_project --object my_object\n\n'
        return 0
    fi
    if [[ $applied -eq 1 ]]; then
        info "jm is linked into ${bin}; jrx puts it on this shell's PATH"
        info "when this install exits — just-makeit is ready:"
        printf '\n    jm new my_project --object my_object\n\n'
    else
        warn "${bin} is not on PATH, so jm is linked but not found yet."
    fi
    warn "To keep ${bin} on PATH in new shells, run once:"
    printf '\n    jrx update-path\n\n'
    warn "(jbx update-path, with a just-runit older than 0.19.0)"
    warn "or, without jrx, add this line to ~/.bashrc or ~/.zshrc:"
    printf '\n    export PATH="$HOME/.local/bin:$PATH"\n\n'
)

# ── 7b. In a project root: the project's venv, nothing linked ─────────────────
#
# The venv is the project's own .venv, so jm is on PATH exactly when that
# venv is: nothing goes into ~/.local/bin, where it would outlive the
# project, and no `jrx update-path` hint is printed. Under jrx, the venv's
# bin goes on the caller's PATH through the marker.
_jm_project() (
    set -euo pipefail
    local venv
    venv="$(cd -P -- "$1" >/dev/null && pwd -P)"
    printf '\n'
    info "jm is installed in this project's venv, ${venv};"
    info "it is on PATH whenever that venv is active:"
    printf '\n    source %s/bin/activate\n\n' "$venv"
    if _jm_mark "${venv}/bin"; then
        info "jrx puts ${venv}/bin on this shell's PATH when this install"
        info "exits — just-makeit is ready:"
        printf '\n    jm new my_project --object my_object\n\n'
    fi
)

# Under the jrx shell function -- just-runit's jbx-shell.sh exports
# JB_CALLER_APPLIES=1 and JB_RELOAD_MARKER for the script it runs -- a
# `path DIR` line appended to the marker puts DIR first on the CALLER's
# PATH when this script exits. Appended, never truncated: more than one
# writer may share the file. Succeeds only when the line was written; an
# unwritable marker is named, so jm is never claimed ready on a PATH it
# will not reach.
_jm_mark() {
    [[ "${JB_CALLER_APPLIES:-}" == 1 && -n "${JB_RELOAD_MARKER:-}" ]] \
        || return 1
    if printf 'path %s\n' "$1" 2>/dev/null >>"$JB_RELOAD_MARKER"; then
        return 0
    fi
    warn "could not write jrx's reload marker ${JB_RELOAD_MARKER};"
    warn "$1 is not put on this shell's PATH."
    return 1
}

# ── 8. Run, then link or activate ─────────────────────────────────────────────

# `return` succeeds only in a sourced file: `. <(curl ...)` and jrx's
# `bash -c ". install.sh"` are sourced, `bash install.sh` and a pipe are not.
_jm_sourced=0
(return 0 2>/dev/null) && _jm_sourced=1

_jm_install
_jm_status=$?
if [[ $_jm_status -eq 0 && $_jm_check -eq 0 ]]; then
    if [[ $- != *i* && $_jm_mode == project ]]; then
        _jm_project "${_jm_venv}"
    elif [[ $- != *i* ]]; then
        _jm_link "${_jm_venv}"
    fi
    if [[ $_jm_sourced -eq 1 ]]; then
        # shellcheck source=/dev/null
        source "${_jm_venv}/bin/activate"
        if [[ $- == *i* ]]; then
            printf '\n'
            info "Venv activated — just-makeit is ready:"
            printf '\n    just-makeit new my_project --object my_object\n\n'
        fi
    fi
fi
if [[ $_jm_sourced -eq 1 ]]; then
    unset -f _tty info ok skip will warn die _spin _detect_mgr _need \
        _install_apt _install_dnf _install_pacman _install_zypper \
        _install_apk _install_brew _jm_install _jm_link _jm_where \
        _jm_project _jm_mark _bootstrap_pip _jm_sha256_is _make_venv
    unset _JM_PIP_URL _JM_PIP_SHA256
    unset _jm_check _jm_force _jm_venv _jm_badflag _jm_arg _jm_sourced \
        _jm_mode
    # eval expands the status before the unset runs, so it outlives its name.
    eval "unset _jm_status; return ${_jm_status}"
fi
exit "$_jm_status"
