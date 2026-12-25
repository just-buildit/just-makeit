- **`[project] umbrella_include` adds public headers jm did not generate to the
    umbrella header** (gh-3133), after jm's own: `["stream/stream.h"]`. An
    include written there by hand was removed by the next `jm apply`. An entry
    that names no file, or a header jm already includes, is refused.
