- **Ctrl-C during a constructor that waits is `KeyboardInterrupt`** (gh-3185).
    When `create()` returned NULL because a signal ended its wait, the binding
    raised the constructor's own error and the `KeyboardInterrupt` was lost. It
    now raises an error that is already set, or a pending signal's, before its
    own: for objects, views, handles and their factories, capsules and
    composers. With nothing pending nothing changes. `jm apply` updates the
    constructors a project keeps.
