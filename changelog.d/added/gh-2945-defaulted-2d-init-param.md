- **An empty input to a defaulted array is an absent one (gh-2945).** `[]`\\n or any size-0 array reaches C as `NULL`, length or extents `0`, on a\\n constructor, a method and a function. A `variable_output` method sized\\n from a defaulted array segfaulted when it was omitted; it no longer\\n does. A `default` nothing reads (a handle method's array arg, a\\n composer `bytes` / `complex` field, an `optional` array, an\\n `array_args` row, a `path` / `bytes` init-param) is refused at load.\\n- **A 2-D array init-param takes `default = "[]"` (gh-2945).** gh-1005's
    refusal recommends exactly that, and jm then refused it as 1-D only. Omitted
    or `None`, it now reaches the constructor as `NULL, 0, 0`, under the extent
    names `derived` gives. A defaulted 1-D array's `derived` is applied too (it
    was silently ignored, so `create()` and its callers change for such a row).
    Every omittable array's stub is now `T | None = None`, where a defaulted one
    said `T = ...` and refused a `None` the binding accepts. A 3-D `T[][][]`,
    which was silently bound as 2-D, is refused, as is a `derived` name used
    twice, and a refusal no longer
    recommends `default = "[]"` where jm would refuse it.
