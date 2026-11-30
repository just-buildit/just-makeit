- **A constructor that takes no arguments refuses them** (gh-3006). An object
    or view with no constructor keyword (`no_state`, or only `no_ctor`, array
    or opaque state) parsed nothing, so `Hd(1, 2, bogus=3)` built the object
    and dropped all three. It raises `TypeError` now, and a module's `.pyi`
    says `def __init__(self)` where some said `*args, **kwargs`. A standalone
    object picks this up on `jm apply`, as does a module object with
    `fragment = "generated"`. Any other module object's binding fragment is
    yours once written and keeps `(void)args; (void)kwds;`; replace those two
    lines, or set the file aside, `jm apply` to render it again, and carry your
    own edits across.
