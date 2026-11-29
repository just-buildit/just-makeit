- **With `create_impl`, nothing generated says what a field holds after
    construction (gh-2959).** The class Examples read each state field back at
    its declared default, and the generated C and Python accessor tests
    asserted it, so a body that set a field to anything else shipped a red
    CTest, a red pytest and a red doctest. An object declaring `create_impl`
    or `create_impl_file` now claims no initial value; the accessors are still
    round-tripped.
