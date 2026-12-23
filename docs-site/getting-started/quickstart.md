---
title: Quickstart (5 minutes)
---

# Quickstart (5 minutes)

This quickstart starts the local Playback server, records one trace from a small agent and finds that trace in the dashboard.

You need `playback` installed as described in [Install](install.md). No model provider, API key, network connection or example package is required.

## Run the example

The transcript below starts `playback-server --memory --port 4399`, runs its commands in a fresh temporary directory and stops the server afterwards. Commands are shown for a POSIX shell (Linux, macOS or Git Bash on Windows), and transcript blocks are run and checked by `scripts/run_transcripts.py` from a repository checkout. To follow along by hand, start `playback-server --memory --port 4399` in another terminal first, then type the commands after `$`.

```transcript name=first-trace service="playback-server --memory --port 4399" wait_port=4399
$ python - <<'EOF'
import playback as pb


@pb.recorded_tool("lookup_order")
def lookup_order(order_id):
    return {"order_id": order_id, "status": "shipped"}


pb.init("http://127.0.0.1:4399", service_name="quickstart")
with pb.span("quickstart.handle", {**pb.run_attributes(agent="quickstart"),
                                   "playback.input": "Where is order TS-10007?"},
             trace_id="a1b2c3d4e5f60718293a4b5c6d7e8f90") as root:
    order = lookup_order("TS-10007")
    answer = f"Order {order['order_id']} is {order['status']}."
    root.set_attribute("playback.output", answer)
    print(answer)
    print(root.trace_id)
pb.flush()
EOF
Order TS-10007 is shipped.
a1b2c3d4e5f60718293a4b5c6d7e8f90
$ curl -s http://127.0.0.1:4399/api/health
{"ok": true, "traces": 1}
$ curl -s 'http://127.0.0.1:4399/api/traces?experiment=exclude' | python -c 'import json, sys; t = json.load(sys.stdin)["traces"][0]; print(t["traceId"], t["name"], t["toolCalls"], t["fixtures"])'
a1b2c3d4e5f60718293a4b5c6d7e8f90 quickstart.handle 1 1
exit 0
```

## Open the dashboard

To inspect the trace in the dashboard, start `playback-server --memory --port 4399` in a terminal, run the three commands from the transcript (the heredoc, then the two curl commands) in another terminal, and open `http://127.0.0.1:4399`. It opens on Runs; the list shows one run with:

- agent `quickstart`
- input `Where is order TS-10007?`
- output `Order TS-10007 is shipped.`
- one tool call, `lookup_order`, with a recorded tool fixture
- one fixture in total

It is a normal production run, so it is visible without including test runs. Open it to see its steps, the tool call and what came back.

Next, turn a trace like this into a lasting regression test - and learn when to replay, when to run live, and how baselines and gates work: [From failing run to passing regression test](../guides/first-regression-test.md).
