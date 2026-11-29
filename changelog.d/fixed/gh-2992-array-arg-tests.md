- **Generated tests pass a required init-param beside an `--array-arg`
    (gh-2992).** An object with an `--array-arg`, state and a required
    init-param got a `test_getter_setter` and a `test_reset` that built it
    from the array alone, so both failed with `TypeError`. They now pass the
    same arguments every other generated test does.
