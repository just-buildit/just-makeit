- **A composer's member table is now exactly what it renders, and what that
    uncovered is fixed (gh-2908).** The collision check's derived test only saw
    members the test fixture turned on, so conditional ones rested on
    hand-written rows. Missing from the table, and now refused: a serializer
    named `methods` or `getset` (the type's table redeclared), a `complex` or
    owned-pointer source field named `bytes` (`_attach_bytes` twice), a factory
    named twice (`_factory_<name>` twice), a factory named for a type of its
    module, composer or handle (the type silently replaced it), and an
    `extra_methods` row named for a delegated generator method (one silently
    replaced the other). Composer factories with no `oo.discriminant` are
    refused too; they did not compile. An `extra_methods` row whose `type` is
    the source, segment or timeline type was declared and bound nowhere: it is
    now on that type's method table and `.pyi` class, and a `type` that is none
    of the module's types is refused. So are two of a composer's types given
    one name, and a type named `<Composer>Stream` on a composer with
    `stream`, the iterator type's name; both applied and did not compile.
