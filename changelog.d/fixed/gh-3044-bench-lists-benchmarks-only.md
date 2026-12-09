- **`jm bench` launches only the files that hold a benchmark (gh-3044).** The
    Python side gave every file `python_files` matched its own
    `pytest --benchmark-only` run, and a plain test file's run selected
    nothing: on doppler 417 of 523 launches a pass, 142 s of 885 s. The
    listing now keeps a test only if `benchmark` is in its fixture closure,
    so a benchmark in a `test_*.py` file, or one reaching the fixture through
    a conftest fixture, still runs.
