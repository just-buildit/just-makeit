- **A composer refuses the arguments it dropped** (gh-3006). `Mix(a, b)`
    composed `a` alone, and a positional beside `segments=` was ignored. Both
    raise `TypeError`. A composer's binding is generated, so `jm apply` brings
    it; a caller passing more than one positional now has to pass a list.
