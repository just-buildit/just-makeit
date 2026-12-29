- **A project can keep its own keys on a method entry without a warning**
    (gh-3168). `[project] method_keys = ["caller_data"]` names them, as
    `composer_field_keys` does for a composer's field rows. Any other
    unknown key on a method still warns, and a name jm itself reads there
    is refused.
