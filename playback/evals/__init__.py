"""Run and compare agent experiments against recorded Playback traces.

Example:
    ```python
    from playback.evals import contains, run_experiment
    ```
"""
from ..compare import compare_experiments, summarize_experiment
from .client import ServerClient, ServerError
from .gates import evaluate_gates
from .runner import AgentContext, metrics_of, record_dataset, run_experiment
from .scorers import (
    ScoreContext,
    Scorer,
    contains,
    contains_expected,
    custom,
    llm_judge,
    matches,
    max_cost,
    max_latency,
    no_errors,
    no_tool_errors,
    normalize_result,
    not_contains,
    scorer,
    text_of,
    valid_json,
)

__all__ = [
    "AgentContext", "ScoreContext", "Scorer", "ServerClient", "ServerError", "compare_experiments", "contains",
    "contains_expected", "custom", "evaluate_gates", "llm_judge", "matches", "max_cost", "max_latency", "metrics_of",
    "no_errors", "no_tool_errors", "normalize_result", "not_contains", "record_dataset", "run_experiment", "scorer",
    "summarize_experiment", "text_of", "valid_json",
]
