- **An array given as a result field is pointed at what declares it.**
    `result_fields` with a type such as `uint64_t[]`, and
    `--result-field name:uint64_t[]`, were refused as an unknown type with
    no word on what to write instead. On a method, both refusals now name
    `variable_output` and `multi_output`, which return several arrays from
    one call; on a module function, array params with `out = true`
    (`--out-param`), which the caller passes in.
