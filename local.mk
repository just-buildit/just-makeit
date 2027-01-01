# Repo-local make targets. standard.mk includes this if present, and it may
# only ADD targets — redefining a standard one makes it the fork the standard
# exists to prevent. Anything named here goes into LOCAL_TARGETS, which puts it
# in `.PHONY`, in `make help`, and under the same gates as a standard target.
#
# `examples-clean` is just-makeit's alone. It does NOT belong in HAS_EXAMPLES:
# doppler has examples too, but cleans them from its own `clean`, so a required
# EXAMPLES_CLEAN_CMD would force it either to give up `test-examples` or to
# invent a command for a target it does not want — a fake target advertised in
# `help`, which is the ghost shape one level up.
LOCAL_TARGETS = start-here examples-clean install-deps-dev tool-install \
                conflict-check \
                complex-spelling-check code-span-check text-encoding-check \
                windows-shell-check \
                coverage-subprocess-check coverage-shard \
                gates-index gates-declared-check \
                doppler-pin-check consumer-smoke install-history-update \
                ci-test-legs ci-pythons ci-leg-margin ci-nightly-red \
                site-files \
                test-compiled test-presets

# The entry point for someone new to this repo. It is a SIGNPOST, not a copy:
# every line either links to the source that owns that answer, or reports state
# measured right now. Nothing here restates content that lives elsewhere,
# because a second copy of the rules is the drift this whole standard exists to
# prevent — and it would be a copy nobody thinks to check.
#
# That is also why it names only `help`, the one target the standard
# guarantees, and takes the canonical URL from the variable the drift gate
# actually fetches rather than hardcoding it.
#
# The readiness block is the part a document genuinely cannot do: it answers
# "what do I still need to do", for you, at the moment you ask.
#
# Local for now. If doppler wants one too, criterion 10 says it stops being
# local and moves into the standard.
start-here: ## Start here: where the answers live, and what you still need
	@echo ""
	@echo "  just-makeit — development"
	@echo ""
	@echo "  Every target that exists   make help"
	@echo "  This repo                  docs/developers/START_HERE.md"
	@echo "  The shared targets         $(if $(STANDARD_URL),$(STANDARD_URL),(drift gate off))"
	@echo "    vendored, never edited here; usage and the full contract:"
	@echo "    https://github.com/just-buildit/just-buildit.github.io#using-standardmk"
	@echo ""
	@$(MAKE) -s gates-index
	@echo "  Readiness"
	@hook=$$(git rev-parse --git-path hooks/pre-commit 2>/dev/null); \
	 if [ -n "$$hook" ] && [ -f "$$hook" ]; then \
	     echo "    ok    git hook installed"; \
	 else \
	     echo "    todo  git hook missing            -> make setup"; \
	 fi
	@if $(RUFF) --version >/dev/null 2>&1; then \
	     echo "    ok    dev tools available"; \
	 else \
	     echo "    todo  dev tools not synced        -> make setup"; \
	 fi
	@if $(MAKE) -s standard-check >/dev/null 2>&1; then \
	     echo "    ok    standard.mk matches canonical"; \
	 else \
	     echo "    todo  standard.mk drifted or unreachable -> make lint"; \
	 fi
	@echo ""

examples-clean: ## Remove build artifacts from every example
	@for d in examples/*/; do \
	    [ -f "$$d/Makefile" ] && $(MAKE) -C "$$d" clean 2>/dev/null || true; \
	done
	find examples -name "*.so" -o -name "*.pyd" | xargs rm -f 2>/dev/null; true

# ── the two CI reached around the Makefile for ──────────────────────────────
# Both existed only as raw commands in ci.yml. skills://make-ssot: if a target
# does not exist for what you need, that is a gap in the Makefile — reaching
# around it just moves the drift somewhere nobody looks.

# `install-deps` (standard) installs bootstrap.toml's system packages with no group
# and no source selector, which is why ci.yml called `jrx` directly for the dev
# group and picked apt/brew in YAML. This ADDS a sibling rather than
# redefining the standard target — local.mk may only add, and make would warn
# about the override anyway.
#
# The source follows the OS, chosen here rather than in a workflow `if:`, so
# the choice lives with the command it qualifies.
INSTALL_DEPS_GROUP  ?= dev
INSTALL_DEPS_SOURCE ?= $(if $(filter Darwin,$(shell uname -s)),brew,apt)

install-deps-dev: ## Install the dev-group system packages (bootstrap.toml)
	@command -v jrx >/dev/null 2>&1 \
	    || curl -fsSL https://just-buildit.github.io/get-jb.sh | bash
	PATH="$$HOME/.local/bin:$$PATH" \
	    jrx install-deps -g $(INSTALL_DEPS_GROUP) -s $(INSTALL_DEPS_SOURCE)

# `uv tool install .` is the ONLY check that this package installs on every
# OS x Python leg, so it is load-bearing — and it was hand-rolled in ci.yml
# three times, retry loop and all. A transient curl SSL blip has failed it
# (exit 35, macOS), so the retry is real; three copies of it are not.
TOOL_INSTALL_ATTEMPTS ?= 3

tool-install: ## Install this package as a uv tool (retries a network flake)
	@for attempt in $$(seq 1 $(TOOL_INSTALL_ATTEMPTS)); do \
	    $(UV) tool install . && exit 0; \
	    echo "uv tool install attempt $$attempt failed (transient?); retrying…"; \
	    sleep 10; \
	done; \
	echo "::error::uv tool install failed after $(TOOL_INSTALL_ATTEMPTS) attempts"; \
	exit 1

# gh-974: a merge-conflict marker that reached the published docs site and sat
# there for ten days and a release. The check lives in a script rather than in
# this recipe so its own gate can run it over seeded files — a lint target that
# can only be exercised by corrupting the repo is a target nobody proves.
#
# Hung off `lint` because CI runs `make lint` and nothing
# else, and a rule in the Makefile is a rule tests/test_lint_ssot.py rejects.
lint: conflict-check

conflict-check: ## Fail on a merge-conflict marker in a tracked text file
	@scripts/conflict-check.sh

# gh-1246 changed generated C to the `_Complex` spelling. The sweep that came
# with it covered tests/, examples/ and docs/; nobody looked in .github/, and
# artifact.yml's pre-publish smoke patches a stub through a regex anchored on
# the old one. It matched nothing and failed all TWELVE legs -- in the v0.74.0
# RELEASE run, after the tag was pushed, not in a PR. A second copy of the same
# logic was in the shipped scripts/docker-e2e.sh.
lint: complex-spelling-check

complex-spelling-check: ## Fail on the pre-gh-1246 `complex` spelling outside its allow-list
	@scripts/complex-spelling-check.sh

# gh-1779: a code span hand-wrapped across an indented line break gets the
# indent joined into it by mdformat, and renders as `jm   upgrade` on the docs
# site. The changelog gates refuse it in changelog.d/ (gh-1630); this is the
# same reader over every other tracked Markdown file. Why the scope stops
# where it does: the script's docstring.
lint: code-span-check

code-span-check: ## Fail on a whitespace run inside a Markdown code span
	@python3 scripts/check_code_spans.py

# just-bashit#269/#270: native Windows is served from PowerShell (get-jb.ps1,
# a native jrx, install-deps.ps1); Git Bash and MSYS2/UCRT are not a
# supported way to run the tools. docs/windows.md still sent the reader to
# `make install-deps` from Git Bash after that decision, so the live docs are
# held to it here. MinGW is NOT matched -- the docs name it only to say it
# is retired; why that beats an allow-list: the script's docstring.
lint: windows-shell-check

windows-shell-check: ## Fail on Git Bash/MSYS2/UCRT guidance in the live docs
	@python3 scripts/check_windows_shells.py

# gh-2654: a test wrote an em dash with `Path.write_text(text)`, no
# `encoding=`, and only the Windows leg -- cp1252 -- failed. ruff's PLW1514
# sees a call only when it can infer a Path (9 of ~1360 here), so the call
# shape is read by name; the script's docstring has the measurement. The
# vendored `.py` files are fixed in canonical, never here, so they are
# passed as excludes from the one list that names them.
lint: text-encoding-check

text-encoding-check: ## Fail on text file I/O with no explicit encoding=
	@python3 scripts/check_text_encoding.py \
	    $(addprefix --exclude ,$(filter %.py,$(VENDORED_FILES)))

# A RATCHET (gh-2920), hung off `lint`: it fails once the pin lags doppler's
# latest by more than MAX_LAG minor releases (scripts/check_doppler_pin.py,
# the one source). Not equality: the pin drifts because doppler published,
# not because of the change being linted -- measured 2026-08-30, five doppler
# releases in thirty days -- so `pin == latest` would redden this repo weekly
# over someone else's cadence, the `standard-check` shape. Advisory, it sat
# 29 releases behind while saying so. Offline it reports and passes.
lint: doppler-pin-check

doppler-pin-check: ## Fail when the nco_tone doppler pin lags latest past MAX_LAG
	@python3 scripts/check_doppler_pin.py

# gh-978: hung off `coverage-gate` rather than `lint`, because that is the
# target whose environment it is about — and the one CI runs with pytest-cov
# present. A pytest test could not host this: `make test` runs the suite
# without that plugin, so the check would skip, and a skip is not a pass.
#
# COVERAGE_ENV is passed in rather than defaulted inside the script, so this
# proves the Makefile's own value works. Break COVERAGE_ENV and this goes red.
#
# gh-2078: in CI the suite runs in `coverage-shard` jobs, so the check runs
# there, in each environment that produces data. `coverage-gate` with
# COVERAGE_FROM_SHARDS only combines what they left, and runs no test whose
# environment the check could vouch for.
coverage-gate: $(if $(COVERAGE_FROM_SHARDS),,coverage-subprocess-check)

coverage-subprocess-check: ## Prove a CLI-driven test counts toward coverage
	@$(COVERAGE_ENV) $(DEV_RUN) sh scripts/coverage-subprocess-check.sh

# gh-2078: one shard of the Coverage suite, its data left in
# COVERAGE_SHARD_DIR for `make coverage-gate COVERAGE_FROM_SHARDS=1` to
# combine and gate (the Makefile's Coverage section has the design). The
# junit.xml lands there whatever the outcome, so a red shard still reports
# its failures; the data moves only from a green run, so the gate can never
# certify a shard whose tests failed.
coverage-shard: coverage-subprocess-check ## Run shard COVERAGE_SHARD=K of the Coverage suite (gh-2078)
	@rm -rf "$(COVERAGE_SHARD_DIR)" && mkdir -p "$(COVERAGE_SHARD_DIR)"
	$(COVERAGE_SHARD_CMD); rc=$$?; \
	    if [ -f junit.xml ]; then mv junit.xml "$(COVERAGE_SHARD_DIR)/"; fi; \
	    if [ $$rc -eq 0 ]; then mv .coverage "$(COVERAGE_SHARD_DIR)/"; fi; \
	    exit $$rc

# The obligations this repo's gates enforce, printed from the gates.
#
# A gate teaches at the moment it fires, and by then the work is done. Five
# times in one session a change was correct and its surrounding contract was
# not, and every one was caught late. This is the same list, up front — at
# session start, via ~/.claude/hooks/maintainer-role.sh, which is the one
# moment it can still change what someone does.
#
# DERIVED, never written: each gate declares its own obligation where it
# lives, so a catalogue cannot drift from the gates it claims to describe.
# Which files *could* declare one is not derivable — measured, not assumed:
# the "scans the repo" tell picks 109 files loosely and 14 tightly, and the
# 14 miss four of the five that actually caught something. So a human
# declares and the RATCHET refuses shrinkage, which is this repo's idiom for
# a judgement no predicate can make.
#
# The ratchet's floor is derived as well: the gates declared at the merge
# base with GATES_BASE, read by the same parse (gh-2038). It was a committed
# file, and every two PRs adding a gate conflicted on it. GATES_BASE is
# CHANGELOG_BASE because the question is the same one -- what did this branch
# start from -- and CI already passes the PR's base SHA as that, with the
# full history the merge base needs.
GATES_BASE ?= $(CHANGELOG_BASE)

lint: gates-declared-check

gates-index: ## The obligations this repo's gates enforce
	@python3 scripts/gates-index.py

gates-declared-check: ## Verify no gate declared at the merge base was dropped
	@python3 scripts/gates-index.py --check --base '$(GATES_BASE)'

# gh-1590: the acceptance test for epic gh-1584 -- jm packages installed the
# documented way and consumed by the official pkg-config and CMake
# instructions. Here it installs to a temp prefix (or PREFIX) with the
# documented hints; CI sets CONSUMER_SMOKE_DEFAULT_PREFIX=1 on a throwaway
# runner to install to the default prefix and consume with no hints at all.
consumer-smoke: ## Install jm packages, consume them by the official instructions
	JM='$(JM)' bash scripts/consumer-smoke.sh

# gh-1589: the commands every released jm rendered in the root install
# section, so `jm adopt --packaging` can tell an older jm's command from one
# an author added. It only grows; a test fails when the current template
# renders a command it lacks, so run this with any change to that section.
install-history-update: ## Record the root install section's commands for adopt
	@python3 scripts/install_history.py
	@$(RUFF) format -q src/just_makeit/_installhistory.py

# gh-2125: which `test` legs a ci.yml run owes, from the matrix the
# toolchain job's `legs` step declares (MATRIX, TRIM) and the run's EVENT
# and TESTED, all read from the environment as that step sets them. A PR
# runs each TRIM os at its oldest and newest Python only; the push that lands
# a PR whose tree it tested runs exactly what that PR trimmed; anything else
# runs every leg. tests/test_own_ci_matrix.py runs it for each event.
# gh-2626: no workflow lists a Python. The planner fills each matrix from the
# pyproject classifiers, the one declaration, and prints every LEGS_<NAME>
# (the examples' legs, artifact.yml's smoke legs) with each Python named by
# its place among them; `ci-pythons` prints the list itself.
ci-test-legs: ## Print a CI run's legs (MATRIX, TRIM, EVENT, TESTED, LEGS_*)
	@python3 scripts/ci-test-legs.py

ci-pythons: ## Print the Pythons jm supports (the pyproject classifiers)
	@python3 scripts/ci-test-legs.py pythons

# gh-2949: a `test` leg's last step. Fails the leg past 75% of its budget
# (LEG_BUDGET, the leg's `timeout` from ci-test-legs' MATRIX), timed from
# LEG_START, naming the leg (LEG) and the CPU it drew.
ci-leg-margin: ## Fail a CI test leg past 75% of its budget (LEG_START, LEG_BUDGET, LEG)
	@python3 scripts/ci-leg-margin.py

# gh-2773: a red nightly opens ONE issue labelled `nightly-red`, or comments
# on the open one, and never closes anything. ci.yml's `nightly-red` job
# runs this after `CI passed` fails on a schedule run; it reads the run from
# the GITHUB_* variables Actions sets, and any event but `schedule` reports
# nothing. tests/test_gh2773_nightly_red.py drives it with `gh` faked (GH).
ci-nightly-red: ## Open or update the nightly-red issue for a red nightly run
	@python3 scripts/nightly-red.py

# The files the published site carries that the docs build does not make:
# `install.sh` (what `curl -fsSL <site>/install.sh` fetches), its Windows
# twin `install.ps1` (what `irm <site>/install.ps1 | iex` fetches, gh-2601)
# and `aliases.toml` (what `jrx just-makeit:NAME` reads first). It is the ONE
# recipe `DOCS_BUILD_CMD` runs after the zensical build, and the one
# tests/test_aliases_toml_published.py runs into a temporary SITE_FILES_DIR,
# so the test reads what the real build copies and needs no zensical.
SITE_FILES_DIR ?= site
site-files: ## Copy install.sh, install.ps1 and aliases.toml into SITE_FILES_DIR (default site/)
	mkdir -p $(SITE_FILES_DIR)
	cp install.sh $(SITE_FILES_DIR)/install.sh
	cp install.ps1 $(SITE_FILES_DIR)/install.ps1
	cp aliases.toml $(SITE_FILES_DIR)/aliases.toml

# gh-2294: every test that compiles C through tests/_cbuild.py, the one
# compile helper, which speaks clang-cl as well as cc. ci.yml's Windows job
# runs this, so those fixtures -- an extension built from a generated
# `_ext.c`, a header compiled to an object -- run under clang-cl, which
# nothing in jm's own suite did before. Derived, never listed: a file is in
# the moment it imports the helper. The project-env files are left to their
# own Windows line (PROJECT_ENV_TESTS). On Linux and macOS `test` already
# runs every one of these.
COMPILED_TESTS = $(filter-out $(PROJECT_ENV_TESTS),$(shell grep -lE \
                 '^(import _cbuild|from _cbuild import )' tests/test_*.py))

test-compiled: ## Run every test that compiles C through tests/_cbuild.py (gh-2294)
	$(PYTEST) $(PYTEST_PARALLEL) -v $(COMPILED_TESTS)

# `test-examples` runs this file too, in the project env. That env does not
# install on Windows ARM64 (zensical ships no wheel for it), and the presets
# test needs only numpy, so CI's ARM64 job runs it here, in the isolated one.
test-presets: ## Build and test a project through its CMake presets (gh-3200)
	$(PYTEST) -v tests/test_gh1376_presets_build.py
