- **A param whose `header` is missing gets a note (gh-3003).** jm leaves the
    `#include` out of `_core.h` when the file is not under `native/inc`, and said
    nothing, so the first sign was the compiler's `unknown type name`. `apply`,
    `status` (as `OMITTED HEADER`, and `omitted_headers` in `--json`) and the verbs
    that declare a param now name the param, its type, the header and what to do.
    It never changes an exit code: jm cannot know what the build supplies. It
    covers `object` references, capsule params, method params and views.
