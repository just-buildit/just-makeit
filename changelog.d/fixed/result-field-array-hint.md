- **An array given as a result field is pointed at `multi_output`.**
    `result_fields` with a type such as `uint64_t[]`, and
    `--result-field name:uint64_t[]`, were refused as an unknown type with
    no word on what to write instead. Both refusals now say that a method
    returns several arrays from one call with `variable_output` and
    `multi_output`.
