- **`jm object --impl reset::` records the body it lifts (gh-2991).** The
    manifest said nothing about it, so `jm status` reported the new object's
    `.pyi` and pytest file `STALE`, and `jm apply` wrote back a claim that
    `reset()` restores every declared default, over a body jm had not
    written. The lifted body, after `--replace`, is now an inline
    `reset_impl`, so `apply`, `regenerate` and `add` re-stamp it.
    Behaviour change: three things that were accepted are now refused.
    `--impl reset::` with `--no-reset`, which dropped the body without
    saying so: drop one of the two flags. And two bodies. For one
    holding a `{component}`-family placeholder, rewrite it as you lift, e.g.
    `--replace '{component}::gain'`. For an empty one, drop `--impl reset::`;
    jm then writes `reset()` itself, assigning the state fields.
