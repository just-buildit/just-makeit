- **An output's length is no longer guessed among several arrays**
    (gh-3081). A module function's `out_type` with two or more array params
    allocated its output from the FIRST array's length, and the C, never
    told that length, could not stay inside it: a kernel writing
    `min(a_len, b_len)` returned an uninitialized tail as data, and one
    writing `a_len` read `b` past its end. It is refused now -- by
    `jm function`, `jm method` and `jm apply` / `jm status`, before anything
    is written -- naming every array and the line to add:
    `out_size = "a_len"` keeps today's length, a `min` expression takes the
    shorter, or `out_type = "T[n]"` names an integer param. `out_size` now
    sizes a fixed output too (`jm function --out-size` with `--out-type`);
    it was read for a variable one only. A method's fixed `out_type` with
    two or more array params and no array `arg_type` is refused the same
    way; its remedy is that `arg_type`. One array param is unchanged, and a
    `variable_output` method, whose kernel answers its own `max_out`, is
    untouched. Measured on doppler's manifests: six functions in
    `modules/arith.toml` (`add_q15` ... `mul_q8`) need `out_size = "a_len"`.
