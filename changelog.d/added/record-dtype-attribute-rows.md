- **A row of a `record_dtype` array reads its fields with a dot**: `rows[0].n`
    as well as `rows[0]["n"]`. The array is still a plain `ndarray` and its
    dtype still equals the same fields without it; its `repr` now names
    `numpy.record`. A field named like an
    attribute numpy's scalars have (`flags`, `data`, `size`) needs the brackets.
    An existing project gets it from `jm apply`, and until then `jm status`
    reports a standalone object's binding as STALE.
