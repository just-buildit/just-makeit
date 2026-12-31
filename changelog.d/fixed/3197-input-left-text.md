- **The error for input a `variable_output` method left behind says what to do
    next** (gh-3197). It gives how many samples were not processed, says that
    the block's output is lost, and names `reset()` where the class has one:
    sending the block again would feed the earlier stages twice. With
    `consumed_exact = false` it says `some of the N input samples`.
