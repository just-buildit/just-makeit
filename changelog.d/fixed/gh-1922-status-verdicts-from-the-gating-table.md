- **What `jm status` says gates is now read from the table its exit code is
    summed from** (gh-1922). The KWARGS footer said "Not counted as drift"
    over a finding that was counted and exited 1. The same class:
    `--strict-examples` printed "OK — up to date" and exited 1;
    UNRECONCILED said only a missing guard counted, over a fragment KWARGS
    had counted; `apply` marked `warning !` ("fails `jm status --check`")
    for findings `status_allow` exempts and for ones no `status` row carries
    (an enum reorder, an unclosed or doubled family invocation, a definition
    missing beside extra core sources); and the docs table called
    `SUPERSEDED` advisory, left `ORDER`'s cell blank and lacked several
    headings. Footers that state a verdict now say `Counted as drift:` or
    `Not drift:`, entries under `UNRECONCILED` and `TOKEN WITHOUT KEY` are
    marked `~` rather than `!`, the docs table marks what `status_allow`
    cannot exempt, and which findings gate is unchanged. `--json`'s
    `gating` now names `DROPPED` for an unallowed file too (the count and
    exit are unchanged), the summary line has a `backend-mismatch` term,
    and `BACKEND` says `drift` is not a number of files.
