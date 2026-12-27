#!/usr/bin/env bash
set -euo pipefail

# ── Colors ────────────────────────────────────────────────────────────────────
# Honor NO_COLOR (https://no-color.org) and fall back to plain text when stdout
# is not a terminal, so piped/CI output stays free of escape codes.
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
    C_RESET=$'\033[0m'; C_BOLD=$'\033[1m';   C_DIM=$'\033[2m'
    C_BLUE=$'\033[1;34m'; C_GREEN=$'\033[1;32m'; C_YELLOW=$'\033[1;33m'
    C_RED=$'\033[1;31m';  C_CYAN=$'\033[1;36m'
else
    C_RESET=''; C_BOLD=''; C_DIM=''
    C_BLUE=''; C_GREEN=''; C_YELLOW=''; C_RED=''; C_CYAN=''
fi

# ── Help ──────────────────────────────────────────────────────────────────────

print_help() {
    cat <<EOF
${C_BOLD}just-makeit install-deps${C_RESET} — install build dependencies into a Python venv

${C_YELLOW}USAGE${C_RESET}
  ${C_CYAN}just-makeit install-deps${C_RESET} [OPTIONS] [VENV_DIR]
  ${C_CYAN}jm-install-deps${C_RESET}          [OPTIONS] [VENV_DIR]

${C_YELLOW}ARGUMENTS${C_RESET}
  ${C_BOLD}VENV_DIR${C_RESET}    Path for the Python virtual environment.
              Default: in a project root (the current directory holds
              pyproject.toml or just-makeit.toml) its ${C_DIM}.venv${C_RESET};
              anywhere else the per-user venv under
              ${C_DIM}\${XDG_DATA_HOME:-~/.local/share}/just-makeit/${C_RESET}.
              Never a temporary directory: a reboot may empty it.

${C_YELLOW}OPTIONS${C_RESET}
  ${C_BOLD}--check${C_RESET}     Report what is installed/missing and make no changes.
              Exit 1 if anything is missing, 0 if everything is present.
  ${C_BOLD}-h, --help${C_RESET}  Show this message and exit.

${C_YELLOW}WHAT IT INSTALLS${C_RESET}
  ${C_BOLD}System${C_RESET} (auto-detected per platform):
    cmake, a C compiler (gcc/clang), pkg-config, and patchelf (Linux).
    ${C_DIM}Uses your distro's package manager on Linux, Homebrew on macOS.${C_RESET}
  ${C_BOLD}Python${C_RESET} (inside VENV_DIR):
    numpy and just-makeit.

${C_YELLOW}ENVIRONMENT${C_RESET}
  ${C_BOLD}JM_VENV${C_RESET}         The venv, when no VENV_DIR is given.
  ${C_BOLD}SYSTEM_PYTHON${C_RESET}   Interpreter used to create the venv. Default: ${C_DIM}python3${C_RESET}
  ${C_BOLD}NO_COLOR${C_RESET}        Set to any value to disable colored output.

${C_YELLOW}EXIT STATUS${C_RESET}
  ${C_BOLD}0${C_RESET}   Success, or --check found everything present.
  ${C_BOLD}1${C_RESET}   --check found missing dependencies, or an install step failed.

${C_YELLOW}EXAMPLES${C_RESET}
  ${C_DIM}# the default venv (see VENV_DIR)${C_RESET}
  just-makeit install-deps
  ${C_DIM}# custom venv path${C_RESET}
  just-makeit install-deps ~/my-venv
  ${C_DIM}# dry-run status report, no changes${C_RESET}
  just-makeit install-deps --check
  ${C_DIM}# pick the Python interpreter${C_RESET}
  SYSTEM_PYTHON=python3.12 jm-install-deps
  ${C_DIM}# install and activate the venv in the current shell${C_RESET}
  source \$(which jm-install-deps)
EOF
}

CHECK=0
VENV_DIR=""
SYSTEM_PYTHON="${SYSTEM_PYTHON:-python3}"

for arg in "$@"; do
    case "$arg" in
        -h|--help)  print_help; exit 0 ;;
        --check)    CHECK=1 ;;
        --)         ;;  # end-of-options separator: ignore (path follows)
        *)          VENV_DIR="$arg" ;;
    esac
done

# Where the venv goes: install.sh's rule, a byte-identical copy of its
# `_jm_where` (install.sh is fetched alone and cannot share it);
# tests/test_gh2601_venv_survives.py holds the copies to each other. A
# project's venv and a per-user one are installed alike here: nothing is
# linked into ~/.local/bin, since this runs from a jm already on PATH.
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
read -r _ VENV_DIR < <(_jm_where "$VENV_DIR")

info()  { printf '%s==> %s%s\n' "$C_BLUE" "$*" "$C_RESET"; }
ok()    { printf '%s    ok%s  %s\n' "$C_GREEN" "$C_RESET" "$*"; }
skip()  { printf '%s    ok%s  %s  %s(already installed)%s\n' "$C_GREEN" "$C_RESET" "$*" "$C_DIM" "$C_RESET"; }
will()  { printf '%s  --> %s  %s\n' "$C_YELLOW" "$C_RESET" "$*"; }
warn()  { printf '%s warn%s  %s\n' "$C_YELLOW" "$C_RESET" "$*"; }
die()   { printf '%serror%s  %s\n' "$C_RED" "$C_RESET" "$*" >&2; exit 1; }

# ── Native Windows ────────────────────────────────────────────────────────────
# Git Bash, MSYS2 and Cygwin run this script, but a Windows build uses
# clang-cl and CMake from Visual Studio, which no package manager here
# installs; the manager read as unknown and the run went on to check no
# compiler at all (gh-2601). So it stops, naming what to do instead.
case "$(uname)" in
    MINGW*|MSYS*|CYGWIN*)
        die "install-deps does not install on Windows. Build from a Developer
    PowerShell for VS (Visual Studio 2022+ with the C++ workload and its
    clang-cl component): https://just-buildit.github.io/just-makeit/windows/
    To install jm itself, from PowerShell:
    irm https://just-buildit.github.io/just-makeit/install.ps1 | iex" ;;
esac

# ── Detect package manager ────────────────────────────────────────────────────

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

# ── 1. Check cmake + C compiler + pkg-config + patchelf ──────────────────────

MGR="$(_detect_mgr)"
NEED_CMAKE=0
NEED_PKG_CONFIG=0

# Every system dependency found missing, as the report names it. The install
# step, --check's verdict and the unknown-manager hint all read this one
# list, so a dependency checked below cannot be left out of any of them
# (gh-1972). install.sh keeps the same list.
MISSING=""
_need() {
    MISSING="${MISSING:+${MISSING}, }$1"
    will "$1  (will install via ${MGR})"
}

if command -v cmake >/dev/null 2>&1; then
    skip "cmake $(cmake --version | sed -n 1p | awk '{print $3}')"
else
    NEED_CMAKE=1
    _need cmake
fi

if command -v cc >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1 \
        || command -v clang >/dev/null 2>&1; then
    skip "C compiler ($(command -v gcc || command -v clang || command -v cc))"
else
    _need "C compiler"
fi

# CMake's FindPkgConfig runs pkg-config to configure a project that declares
# `[project] pkg_modules`, and a C consumer reads an installed library's .pc
# through it (gh-1994). Probed by that name alone, not as pkgconf: CMake 3.16,
# a generated project's floor, searches for no other, and every manager's
# package below provides it.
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

if [[ -n "$MISSING" ]]; then
    will "venv at ${VENV_DIR}"
else
    skip "no system packages needed"
fi

if [[ $CHECK -eq 1 ]]; then
    if [[ -n "$MISSING" ]]; then
        printf '\nRun without --check to install.\n'
        exit 1
    else
        printf '\nAll build dependencies are already installed.\n'
        exit 0
    fi
fi

# ── Install missing system deps ───────────────────────────────────────────────

SUDO=""
[[ "$(id -u)" -ne 0 ]] && SUDO="sudo"

# install.sh, fetched alone by curl, cannot source these, so it carries a
# copy; tests/test_gh1972_installers_patchelf.py runs both copies against
# stub package managers and requires the same commands per manager.
#
# Retries cover only a request that ERRORS; a stalled mirror never errors, so
# without a per-request timeout it hangs the caller's job (gh-1792).
_install_apt()    {
    info "apt"
    $SUDO apt-get -o Acquire::Retries=3 \
        -o Acquire::http::Timeout=30 \
        -o Acquire::https::Timeout=30 \
        update -qq \
        && $SUDO apt-get -o Acquire::Retries=3 \
        -o Acquire::http::Timeout=30 \
        -o Acquire::https::Timeout=30 \
        install -y cmake gcc pkg-config patchelf
}
_install_dnf()    { info "${MGR}"; $SUDO "$MGR" install -y cmake gcc pkgconf-pkg-config patchelf; }
_install_pacman() { info "pacman"; $SUDO pacman -Syu --noconfirm --needed cmake gcc pkgconf patchelf; }
_install_zypper() { info "zypper"; $SUDO zypper install -y cmake gcc pkgconfig patchelf; }
_install_apk()    { info "apk"; $SUDO apk add --no-cache cmake gcc musl-dev pkgconfig patchelf; }
_install_brew() {
    if command -v brew >/dev/null 2>&1; then
        [[ $NEED_CMAKE -eq 1 ]] && brew install cmake
        [[ $NEED_PKG_CONFIG -eq 1 ]] && brew install pkg-config
        if ! command -v cc >/dev/null 2>&1; then
            warn "No C compiler. Run: xcode-select --install"
        fi
    else
        warn "Homebrew not found. Install from https://brew.sh"
    fi
}

if [[ -n "$MISSING" ]]; then
    case "$MGR" in
        apt)           _install_apt ;;
        dnf|dnf5)      _install_dnf ;;
        pacman)        _install_pacman ;;
        zypper)        _install_zypper ;;
        apk)           _install_apk ;;
        brew)          _install_brew ;;
        *)
            warn "Unknown package manager — install these manually: ${MISSING}."
            ;;
    esac
fi

# ── 2. Create venv ────────────────────────────────────────────────────────────
#
# `python -m venv` normally bundles pip via ensurepip. Debian/Ubuntu ship
# ensurepip in a separate package, so if the default path fails, create the
# venv without pip and give it one — no sudo or distro package required (the
# script already needs the network to fetch numpy).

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

info "Creating venv at ${VENV_DIR}"
# --clear so a reused dir from a different Python is rebuilt clean, not layered
# into an inconsistent venv (mismatched bin/python vs lib site-packages).
if "$SYSTEM_PYTHON" -I -m venv --clear "$VENV_DIR" >/dev/null 2>&1; then
    ok "venv created"
else
    warn "ensurepip unavailable — downloading pip"
    "$SYSTEM_PYTHON" -I -m venv --clear --without-pip "$VENV_DIR"
    _bootstrap_pip "${VENV_DIR}/bin/python"
    ok "venv created (pip bootstrapped)"
fi

VENV_PYTHON="${VENV_DIR}/bin/python"
VENV_PIP="${VENV_DIR}/bin/pip"

# ── 3. Install Python deps ────────────────────────────────────────────────────

info "Installing numpy and just-makeit"
"$VENV_PIP" install --quiet --upgrade pip
"$VENV_PIP" install --quiet numpy just-makeit
# Verify the installs actually import — a pip that "succeeds" into a mismatched
# tree would otherwise be reported ok with an empty version.
_np=$("$VENV_PYTHON" -I -c 'import numpy; print(numpy.__version__)' 2>/dev/null) \
    || die "numpy did not install into ${VENV_DIR}"
ok "numpy ${_np}"
"$VENV_PYTHON" -I -c 'import just_makeit' 2>/dev/null \
    || die "just-makeit did not install into ${VENV_DIR}"
ok "just-makeit installed"

# ── 4. Activate ───────────────────────────────────────────────────────────────

ACTIVATE="${VENV_DIR}/bin/activate"

if [[ "${BASH_SOURCE[0]}" != "${0}" ]]; then
    # shellcheck source=/dev/null
    source "$ACTIVATE"
    info "venv activated  (${VENV_DIR})"
else
    printf '\n'
    info "Done. Activate the venv with:"
    printf '\n    source %s\n\n' "$ACTIVATE"
fi
