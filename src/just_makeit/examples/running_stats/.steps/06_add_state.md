## 6. Add more state

Track the min and max alongside the running statistics:

```{06_add_state.sh}
```

State is *structural*: `add` rewrites the `my_stats_running_stats_state_t` struct and
the `create()` / `reset()` lifecycle, so it rebuilds the object from the
manifest and merges the change into your sources: your
`my_stats_running_stats_step()` stays as you wrote it, and `create()` /
`reset()` take the new fields. `add` asks before it rebuilds; `--force`
skips the prompt. Now extend the algorithm to use the new `min_val` /
`max_val` fields, by re-running the implement step with the full version:

```{02_step_after.c}
```
