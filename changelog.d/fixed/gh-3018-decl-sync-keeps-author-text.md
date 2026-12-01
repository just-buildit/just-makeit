- **Refreshing a prototype in `_core.h` no longer deletes the author's lines
    above it, adds a conflicting second prototype, or leaves one stale**
    (gh-3018). When a prototype differs from the manifest's, `apply` and the
    verbs that sync a header (`method`, `property`, `view`) replace it. The
    lookup took everything from the first earlier line that began with an
    identifier, so a macro use with no `;` (`P_LIMIT(o)`) above a wrapped
    prototype, and the comment documenting it, were deleted with it, and
    `apply` exited 0. Now only the prototype changes: its name and parameter
    list are found by their parentheses, and what stands above the return
    type is kept. When the return type itself changes beneath something that
    may be the author's (a macro use, an export or attribute macro), jm
    cannot tell where the prototype starts and refuses, naming the header and
    the line, before anything is written.
    - **An unmatched quote** (`don't` in an `#if 0`, `#error can't` in an
        unused `#ifdef`) no longer hides the real prototype, which made `apply`
        add a second one that did not compile. `_code_mask` now ends a string or
        character literal at its line (a line splice continues it, and the
        newline is kept), and a `//` comment runs on past a splice, as C reads
        it. The mask is the same length as the text, with the same lines.
    - **Every declaration is updated.** A prototype under `#ifdef P_WIDE` and
        another under `#else` are both rewritten, planned before anything is
        written; one in `#if 0` is left alone; two that differ from each other
        and both need to change are refused, naming each line. `declared_return`
        answers only when they agree.
    - **An attribute between the `)` and the `;`** (`JM_COLD`,
        `__attribute__((x))`, `[[nodiscard]]`) is kept, and the prototype is
        found, so nothing is added beside it.
    - **A declaration is added only where the header shows it missing.** A
        mention in a comment, a string, a macro body, a call or an `#if 0` does
        not stop it; a use at file scope that jm cannot read refuses, naming
        the line, and changes nothing.
    - A one-line `/** doc */` above a refreshed prototype is left as it is:
        its `@param` lines were written in front of the `/**`, and the header
        stopped compiling. A header with nothing to change is not rewritten;
        one that is changed is written with LF line ends, as always.
