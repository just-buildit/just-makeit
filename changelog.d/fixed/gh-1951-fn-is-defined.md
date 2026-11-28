- **The C function a method's `fn` names is the one jm defines, once, in a
    source the build lists (gh-1951).** `jm method --varargs --fn X` bound `X`
    and wrote a stub defining `<stem>_<name>`, so the extension did not import;
    the stub and the Done line now name `X`. An existing project holding such a
    stub renames the function in `<obj>_<method>_core.c` by hand. A method
    whose `fn` the component already defines (existing C, or one function two
    methods share) gets no second definition. A view's own varargs file is now
    listed in its module's build, a view overriding a parent's varargs method
    appends to the parent's file instead of rewriting it, and
    `jm remove method` names the varargs file and unlists it.
