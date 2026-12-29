- **An object argument of a constructor can have a default that C defines**
    (gh-3159). `default_raw = "standard_frame ()"` on a capsule or `object`
    init-param makes it omittable: left out, `create()` receives what the
    expression returns, and `None` is still `NULL`. The stub says `= ...`.
    jm read no `default_raw` there before, so one already in a manifest takes
    effect now.
