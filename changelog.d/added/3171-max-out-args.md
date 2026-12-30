- **A method's output can be sized by more than its input's length**
    (gh-3171). `max_out_args = ["ctrl"]`, or `jm method --max-out-arg ctrl`,
    also passes the named parameters to `<fn>_max_out()`, in C and in the
    Python `<method>_max_out()`. A rate converter steered by a control lost
    every sample past its input's length, without an error. Without the key
    the generated code is unchanged.
