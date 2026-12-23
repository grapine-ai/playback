---
title: Experiments and statistics
---

# Experiments and statistics

This page explains how an experiment runs dataset items in trials, scores them, estimates uncertainty and compares two experiments.

## Runs and trials

An experiment is configured by a dictionary, usually returned by `config(ctx)` in an eval config file or defined as `CONFIG`:

| Key | Meaning |
|---|---|
| `name` | Experiment name |
| `dataset` | Server dataset name |
| `items` | Inline list of `{id?, input, expected?}` items, used instead of a dataset |
| `agent` | `agent(input, AgentContext) -> output`, which may be async |
| `scorers` | List of `Scorer` objects |
| `trials` | Repeats per item, default 1 |
| `concurrency` | Worker threads, default 4 |
| `thresholds` | `{scorer_name: min_pass_rate}` for CI gates |
| `replay` | Options passed to `Replay.from_options` |

`AgentContext` passed to the agent has the fields `span`, `item`, `trial`, `label` and `args`. Each trial runs in a root span named `experiment.item` with the attributes `playback.experiment` set to `"<name>/<label>"`, `service.version` set to the label, `playback.input` set to the item input and, when replaying a recording, `playback.recording` set to the trace ID. The agent output is stored as `playback.output`.

An item passes a scorer when at least half its trials pass (`>= 0.5`), counting only trials where the scorer produced a result. A trial runs live when `--live` is used or when the item has no recorded `traceId`; the warning about a missing trace is logged only when the run is not live and the item has no `traceId`. A trial's `error` is the agent exception as a string.

## Scorers

A scorer is `Scorer(name, fn)`, `@scorer("name")` or `custom(name, fn)`. Its function receives a `ScoreContext` and returns one of:

- `bool` for pass or fail
- a `float` from 0 to 1, which passes at `>= 0.5`
- a mapping with `pass`, optional `score` and optional `reason`
- `None` when the scorer does not apply to the item; it is not counted

Built-in scorers and helpers exported from `playback.evals`:

- `contains_expected` checks case-insensitively that the output text contains every expected string; it returns `None` when `expected` is `None`.
- `no_errors` and `no_tool_errors` check that the run raised no error and that no HTTP or tool call failed.
- `llm_judge(rubric, *, name="llm_judge", threshold=0.7, enabled=None, config=None, complete=None)` grades the output with a model.
- `contains`, `not_contains`, `matches`, `valid_json`, `max_latency` and `max_cost` cover common text and metric checks.
- `text_of` and `normalize_result` convert outputs and results.

`llm_judge` runs only when `JUDGE_ENABLED` is true, when `complete=` is supplied, or when `enabled=True`. A disabled judge is returned as a scorer with `enabled=False` and the reason `"JUDGE_ENABLED is off"`, and it is omitted from the run. A judge returns `None` for an item whose agent raised an error. If a scorer raises an exception, the trial records `{"pass": False, "score": 0.0, "reason": "scorer error: ..."}`.

## The ScoreContext

`ScoreContext` fields are `input`, `expected`, `output`, `error`, `latency_ms`, `spans`, `trace_id`, `input_tokens`, `output_tokens`, `cost_usd` and `tool_errors`. It also provides:

- `text`: the output in text form
- `attribute(key, default=None)`: the first matching span attribute, searching root-first
- `http_calls()`: HTTP calls as dictionaries with `method`, `url`, `request_body`, `status`, `response_body`, `replayed` and `missed`
- `tool_results()`: recorded tool result strings
- `tool_calls()`: tool calls as dictionaries with `name`, `arguments`, `result`, `error`, `recorded`, `replayed` and `missed`

```python
from playback.evals import ScoreContext, Scorer, scorer


@scorer("has_text")
def has_text(ctx: ScoreContext):
    return bool(ctx.text)


scorers = [has_text, Scorer("no_error", lambda ctx: ctx.error is None)]
```

## Confidence intervals

`wilson(k, n, z=1.96)` returns the observed rate `p`, the Wilson interval `lo` and `hi`, and `n`. It returns zeros for `n == 0`. The interval is the range of plausible true pass rates for the observed sample at 95% confidence with the default `z`; it is wider when there are fewer trials.

The CLI report prints each scorer as `rate (passes/n) 95% CI lo-hi`. A scorer with `n == 0` prints `n/a` because it applied to no item.

## Paired comparison

`compare_experiments(a, b, alpha=0.05)` compares a candidate `b` with a baseline `a`:

- Only items present in both experiments with an identical `itemHash` are paired. The others appear in `excluded` with reason `missing in candidate` or `item content changed`.
- Per scorer, only items where that scorer applied on both sides count.
- A pass to fail pair counts as a regression (`regressions`); a fail to pass pair counts as an improvement (`improvements`).
- `mcnemar(b, c)` uses the exact binomial test when `b + c < 25` and a continuity-corrected chi-square approximation at `25` or more. It returns `p` and `method` (`"none"`, `"exact"` or `"chi2"`).

The comparison result has `baseline`, `candidate`, `pairedItems`, `excluded` and a `scorers` mapping. Each scorer entry has `baselineRate`, `candidateRate`, `delta`, `pairs`, `bothPass`, `bothFail`, `regressions`, `improvements`, `regressedItems`, `improvedItems`, `p`, `method` and `verdict`.

## Verdicts and p-values

There are three verdicts: `"regression"`, `"improvement"` and `"no significant change"`. A scorer is a regression or an improvement only when `p < alpha` (default 0.05) and the corresponding direction has more discordant items; otherwise the verdict is `"no significant change"`.

A p-value answers a plain question: if there were no real change, how likely is a split at least this lopsided? A value below 0.05 is treated as unlikely to happen by chance.

`summarize_experiment(items, scorer_names)` builds the counts, latency, cost, token totals and per-scorer rates with Wilson intervals. `print_comparison` prints the paired rates, delta, regressed and improved counts, p-value, upper-case verdict and regressed item IDs.
