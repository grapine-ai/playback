---
title: Local dashboard
---

# Local dashboard

The dashboard at `http://localhost:4318` has three pages: **Runs** shows what your agent did, **Tests** holds the runs you saved, and **Checks** tells you whether a change is safe to ship.

## Use another port

`4318` is only the default. Start the server on any free port, then point your agent and the CLI at it:

```bash
playback-server --port 5000        # or set PORT=5000
export PLAYBACK_INGEST_URL=http://localhost:5000
python my_agent.py
playback-eval check
```

In PowerShell, use `$env:PLAYBACK_INGEST_URL = "http://localhost:5000"`. You can also put `PLAYBACK_INGEST_URL` in `.env`; call `pb.load_env()` before `pb.init()` so your agent reads it. An address written into your code, as in `pb.init("http://localhost:4318")`, wins over the variable.

**Check my change** in the dashboard uses the port the server is on. `--port 0` picks a free port and prints it.

## First visit

With nothing recorded, the dashboard offers two ways to start, each with Copy buttons.

Try the example:

```text
pip install playback-examples
python -m playback_examples.refund_desk.guided
```

Or connect your own agent by marking the function that runs it:

```python
import playback as pb

pb.init(service_name="my-agent")


@pb.agent
def handle(message):
    return "done"
```

Run your agent once. Its run appears under **Runs**. [Add Playback to your agent](add-to-your-agent.md) shows the full set of changes.

## The example guide

The example adds a short guide with four steps: run it, save a run as a test, check the risky version `2.4.0`, then check the fix `2.4.1`. Steps tick off from what you did with the example, not with your own agents. **Start over** deletes the tests you saved from the example's runs and its check history; runs and starter tests stay. **Remove example** deletes every run, test and check of the example and unregisters it, leaving your own agents alone. **Hide guide** hides it, and **Show example guide** brings it back.

## Runs

Each row says **Worked**, **Problem** or **Failed**, with the input and the answer or error. Filter to **Problems only**, search, choose a time range, or include test runs, which are hidden by default. New runs show a notice above the list; with **Auto-refresh** on, the list updates by itself.

## One run

The top of the page gives the outcome, the question and the answer. **What the agent did** lists one row per step with its duration and success or failure. Select a step to see what was sent, what came back and, for HTTP calls, the request and response. The first failed step is selected for you.

## Save as test

A test is a saved run plus rules. When you check a change, the agent runs again on the same input, and its HTTP and tool calls are answered from the run's recording.

For each step, choose one:

| Choice | Meaning |
|---|---|
| Must happen | The agent has to do this. |
| Only once | Exactly one time. |
| Never | The agent must not do this. |
| Ignore | Not checked. |

Every step starts as **Must happen**. A failed step counts as done, and fails the same way again in the test. You can also require words in the reply. If your agent reports a final result with the `playback.expected` attribute, you can require the same result:

```python
import json

pb.active_span().set_attribute("playback.expected", json.dumps({"decision": "refunded"}))
```

A summary above **Save test** says in plain words when the test will fail. A test also fails when the agent crashes.

## Tests

**Check my change** runs your registered agent against its own tests that have a recording, plus any test with no agent name. When the server holds more than one agent, the **Agent** picker at the top left chooses which one Runs, Tests and Checks show. If the agent declares versions, pick the one to check. The same check runs from a terminal or CI, and exits `1` when any test fails:

```text
python -m playback.cli check
```

## Checks

A check says **Do not ship** when any test failed, listing what broke and how many of those passed earlier. It says **Safe to ship** when all pass, unless there are fewer than 5 tests, which is too few to be confident.

If your change makes a call the recording does not have, the test fails, even when your code [catches the error](add-to-your-agent.md#a-call-that-is-not-in-the-recording-fails-the-test). When that call is intended, **Record the missing call** runs the agent live once and replaces that test's recording.

!!! warning "Recording is a live run"
    It performs real writes. Use a test backend, never production.

## Registering an agent

`@pb.agent` writes the function's location to `~/.playback/agents.json` (or `$PLAYBACK_HOME/agents.json`) when it first runs. The dashboard only runs code listed there, never anything named by a trace. Decorate a top-level function that takes one input. Options:

```python
@pb.agent(name="support", versions={"new-prompt": {"PROMPT_VERSION": "2"}})
def handle(message):
    return "done"
```

Each version is a set of environment variables applied during the check.

## Not in the dashboard

Experiment comparisons, dataset editing, alerts and suggestions have no screens. Use the [command line](../reference/cli/playback-eval.md) and the [server API](../reference/api/server.md). Monitors still run and print alerts to the server log.

## Theme and access

The header button cycles system, light and dark. If the server has an API key, the dashboard asks for it and keeps it in this browser. The local dashboard is for one person on one machine.
