---
title: Build a dataset from real runs
---

# Build a dataset from real runs

This guide shows how to add a production run to a dataset from the dashboard and how to record fixtures for a prepared item list.

## From the dashboard

Open a run in the dashboard and press **Save as test**. Choose what each step must do, then **Save test**. See [Local dashboard](dashboard.md#save-as-test).

The test goes into the dataset `regressions` through `POST /api/datasets/regressions/from-trace` with `{traceId, expected, name}`. The server reads the trace's first `playback.input` attribute and adds an item:

- the item ID defaults to `trace-<first 8 of traceId>`
- `source` is set to `"trace"`
- `traceId` keeps the run's recorded fixtures
- the dataset gets a new version

If no span has a `playback.input` attribute, the request fails with HTTP 422 and `trace has no playback.input attribute (set it on the root span)`.

Set `playback.input` on the root span of the run, for example on your `pb.span(...)` call or with `root.set_attribute`:

```python
import playback as pb

pb.init(service_name="refund-desk")
try:
    with pb.span("refund-desk.handle", {**pb.run_attributes(agent="refund-desk"),
                                        "playback.input": "Where is my refund?"}) as root:
        root.set_attribute("playback.output", "Refund issued.")
finally:
    pb.shutdown()
```

See [Instrument your agent](instrument-your-agent.md) for the full span API.

## From a prepared list

Prepare an `items.json` file:

```json
[
  {"id": "shipped", "input": "Where is order TS-10007?", "expected": "shipped", "note": "known good path"},
  {"id": "refund", "input": "Refund order TS-10008", "expected": "refunded"},
  {"id": "cancel", "input": "Cancel order TS-10009", "expected": "cancelled"}
]
```

Push it to the server with `playback-eval dataset push <name> <file.json>` (add `--server` when the server is not on the default address). The transcript below starts an in-memory server on port 4399, writes `demo.json` with the same three items, pushes `demo-set`, lists datasets and lists experiments; commands are shown for a POSIX shell (Linux, macOS or Git Bash on Windows), and transcript blocks are run and checked by `scripts/run_transcripts.py` from a repository checkout. To follow along by hand, type the commands after `$` and start `playback-server --memory --port 4399` separately. `playback-eval list` prints nothing while the server has no experiments, and the block exits 0.

```transcript name=server-and-dataset service="playback-server --memory --port 4399" wait_port=4399
$ cat > demo.json <<'EOF'
[
  {"id": "shipped", "input": "Where is order TS-10007?", "expected": "shipped"},
  {"id": "refund", "input": "Refund order TS-10008", "expected": "refunded"},
  {"id": "cancel", "input": "Cancel order TS-10009", "expected": "cancelled"}
]
EOF
$ playback-eval --server http://127.0.0.1:4399 dataset push demo-set demo.json
dataset "demo-set" is now v1 (3 items, hash 332e165aa13d)
$ playback-eval --server http://127.0.0.1:4399 dataset list
demo-set  v1  3 items (0 with fixtures)  332e165aa13d
$ playback-eval --server http://127.0.0.1:4399 list
exit 0
```

Create `eval_config.py` naming the dataset and defining the agent and scorers:

```python
from playback.evals import contains_expected, no_errors


def agent(input_value, context):
    return "Order TS-10007 is shipped."


def config(ctx):
    return {
        "name": "refund-desk",
        "dataset": "refund-desk-golden",
        "agent": agent,
        "scorers": [contains_expected(), no_errors()],
    }
```

Then record the items:

```text
playback-eval dataset record refund-desk-golden eval_config.py
```

## Recording fixtures for the list

`dataset record` runs each selected item live once, exports the trace to the server and writes the item's `traceId`. Use `--only id1,id2` to limit the run to chosen item IDs:

```text
playback-eval dataset record refund-desk-golden eval_config.py --only shipped,refund
```

Re-running the command refreshes the recordings. Items with a `traceId` are counted as `with fixtures` in `playback-eval dataset list`.

!!! warning "Recording runs your agent for real"
    `dataset record` calls live tools and services, so run it against a healthy sandbox or staging environment. If the agent raises an exception, the item keeps a `recordError` value, the command reports the failures and warns on stderr, and the exit code stays 0.

See [Datasets](../concepts/datasets.md) and [Experiments and statistics](../concepts/experiments.md).
