## 6. Add more state

```{06_add_state.sh}
```

State is structural, so `add` rebuilds the object from the manifest: the
`my_fir_fir_filter_state_t` struct, `create()`, `reset()` and the accessors
follow the new field, and the change is merged into what you wrote, so your
`my_fir_fir_filter_step()` kernel stays as it is. A lifecycle function you
edited that the change rewrites too is refused, naming it, with nothing
changed. `add` asks before it rebuilds; `--force` skips the prompt. The same
applies when you swap in a longer delay line:

```{06_add_coeffs64.sh}
```
