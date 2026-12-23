---
title: From failing run to passing regression test
omit_toc_title: true
---

# From failing run to passing regression test

This page shows how a real failure becomes a permanent test, and how you know a change did not break it.

## The one idea to hold on to

**We never replay the model; we replay its world.**

When a test runs, your agent code and your model run again, live. The HTTP calls and tool calls around the model are answered from the recording, in the original order, including failures. A recorded `503` comes back as a `503`, every time.

So a passing test means your current code handles those recorded answers correctly. It does not mean a broken backend is fixed, because the backend is not called.

![Diagram: in both modes the agent and model run live. In replay, backend calls are answered from recorded fixtures and the backend is not called; in live mode, calls go to the real backend, which must be running and whose writes persist.](../assets/diagrams/replay-vs-live.svg)

## The steps

![Diagram: find the failing run, make it a test case with an expected outcome, fix the code or the backend, replay against the tape, and let the scorers and gate decide. A backend fix must be re-recorded first because the tape is frozen.](../assets/diagrams/fix-loop.svg)

### 1. Find the failing run

Open **Runs**, choose **Problems only** and open a run. The failed step is already selected, with what was sent and what came back.

### 2. Save it as a test

Press **Save as test**. For each step choose **Must happen**, **Only once**, **Never** or **Ignore**. The choices start from what the run did, so change anything that was wrong. See [Local dashboard](dashboard.md#save-as-test).

For a payment that failed, the test usually asks: does the agent still handle the failure properly? For example, `create_refund` must happen and `create_ticket` must happen.

### 3. Change your agent

Edit the code, prompt or model.

### 4. Check the change

On **Tests**, press **Check my change**, or run:

```text
python -m playback.cli check
```

The agent must be registered with `@pb.agent`. No backend needs to be running.

### 5. Read the result

- **Safe to ship:** every test passed. With fewer than 5 tests the dashboard says that is too few to be confident.
- **Do not ship:** open each broken test and **See the run**.
- **A call that was never recorded:** your change does something new. If it is wrong, the test found a bug. If it is intended, use **Record the missing call** against a test backend.

## When you fixed the backend

The test still replays the old failure, which is correct: it now reads "the agent survives this outage". To also cover the working path, save a new test from a successful run against the fixed backend.

## Larger evaluations

For custom scorers, repeated trials, statistical comparison of two releases and CI thresholds, write an eval config and use `playback-eval run`. See [Gates and CI](../concepts/gates.md) and [Experiments and statistics](../concepts/experiments.md).

## Where to go next

- [How Playback works](../concepts/overview.md)
- [Replay](../concepts/replay.md) - matching, misses and `ReplayMiss`.
- [Recording and fixtures](../concepts/recording.md)
- [Build a dataset from real runs](datasets-from-runs.md)
- [Troubleshooting](troubleshooting.md)
