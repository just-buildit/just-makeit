- **`consumed_fn` on a `variable_output` method** (gh-3175): the binding
    raises `RuntimeError` with both counts when the kernel left input because
    its output was full, with `out=` and without. Those samples were lost in
    silence. A list-of-records method still offers the rest again.
