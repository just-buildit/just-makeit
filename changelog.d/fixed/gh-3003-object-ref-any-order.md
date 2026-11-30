- **An `object` init-param is resolved the same whatever order its producer is
    declared in (gh-3003).** `jm view` checked `object:<comp>` against the whole
    manifest, while `apply` and `status` checked it against the part their replay
    had rebuilt so far, so a manifest `jm view` had accepted was refused with
    "component publishes no capsule". The same refusal, or "undeclared
    component" / "generates no class", met a producer's view class declared
    later, a standalone object naming a later or a module object, and a producer
    in a `handle` or `no_generate` module. All three commands now read the
    complete manifest.
