- **`jm apply` writes none of the files of an object in a `no_generate` module
    (gh-3092).** It still wrote the object's link-check table
    (`test_<obj>_symbols.c`) and its element-contract test
    (`test_<obj>_invariants.py`), and added a `bench_<obj>_core` target to a
    hand-written `CMakeLists.txt` that had none. All are the author's, as the
    docs already said. A table an earlier jm wrote stays where it is; delete it
    if your build does not name it.
