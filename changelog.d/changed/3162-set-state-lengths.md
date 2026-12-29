- **`set_state()` says both lengths when it refuses a state of the wrong
    length** (gh-3162), and that the state may be from another version or
    configuration, or damaged. It said only "state blob size mismatch",
    which the message still begins with. `jm apply` updates an existing
    binding unless its `set_state` wrapper was changed by hand.
