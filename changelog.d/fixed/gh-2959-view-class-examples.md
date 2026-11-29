- **A view's class Examples no longer claim what its constructor decides
    (gh-2959).** A view that takes its parent's arguments read the parent's
    state back at the declared defaults, and demonstrated "Reset restores
    defaults", though its constructor is a C function the author writes. Like
    a view with its own `init_params`, it now shows only how it is built, in
    the `.pyi` and in `tp_doc`. Its `Parameters` block is unchanged.
