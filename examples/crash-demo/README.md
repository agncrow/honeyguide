# Crash demo

![A worker is killed with kill -9 in the middle of a refund, and a second worker finishes the run](../../docs/assets/crash-demo.gif)

One file that shows a Honeyguide run surviving the death of its worker at the worst
moment: in the middle of a refund.

```bash
pip install honeyguide
python crash_demo.py
```

From a clone of the repository: `uv run python examples/crash-demo/crash_demo.py`. It
needs no database server and no API key, and takes about four seconds.

## What happens

1. Worker 1 runs a support agent. The agent looks the order up with a tool and decides to
   refund $42.50, and the action plane sends the refund to a payments API with the
   action's idempotency key.
2. The payments API makes the refund and answers two seconds later. Worker 1 is killed
   with `kill -9` before the answer arrives.
3. Worker 2 takes the run over when worker 1's lease runs out, and resumes it from the
   journal. The triage is already there, so the model is not called again.
4. The refund is still claimed by the dead worker. When the claim expires, worker 2 asks
   the payments API whether a write with the action's idempotency key exists. It does, so
   the refund is not sent again, and the run finishes.

The application part of the script, the workflow, the agent and the action, contains no
code for recovery. The rest starts the two processes, kills the first one and prints what
the run's journal and the payments API's own log record. The output it prints is in
[`expected/crash_demo.txt`](expected/crash_demo.txt), and
[the crash demo page](https://agncrow.github.io/honeyguide/dev/examples/crash-demo/) goes
through what happens and why.

The model is scripted, so the demo runs offline. The lease on a run and the claim on a
write are shortened to a few seconds; the defaults are 30 seconds.
