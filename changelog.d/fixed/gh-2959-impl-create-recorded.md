- **`jm object --impl create::` records the body it lifts (gh-2959).** The
    manifest said nothing about it, so the class Examples read each state field
    back at its default and the generated accessor tests asserted it, over a
    body jm had not written. The lifted body, after `--replace`, is now an
    inline `create_impl`, so `apply`, `regenerate` and `add` re-stamp it.
    Behaviour change: two bodies that were accepted are now refused. For one
    holding a `{component}`-family placeholder, rewrite it as you lift, e.g.
    `--replace '{component}::gain'`. For an empty one, drop `--impl create::`;
    jm then writes `create()` itself, assigning the state fields.
